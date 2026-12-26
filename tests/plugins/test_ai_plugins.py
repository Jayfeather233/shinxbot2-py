"""Tests for the OpenAI (openai) and Gemini (gemini) built-in plugins.

All HTTP traffic goes to in-memory fakes (FakeHTTP / FakeBot); nothing here
touches real APIs or real credentials.  Keys used below are obvious fakes.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import inspect
import io
import json as jsonlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from shinxbot import Message, MsgMeta, Plugin
from shinxbot.config import AppConfig
from shinxbot.cq import cq_encode, trim
from shinxbot.http import HttpRequestError
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime
from shinxbot.storage import read_json, write_json
from shinxbot_plugins.gemini import PLUGIN as GeminiPlugin
from shinxbot_plugins.gemini import plugin as gemini_plugin_module
from shinxbot_plugins.gemini.config import (
    DEFAULT_BASE_URL as GEMINI_DEFAULT_BASE_URL,
)
from shinxbot_plugins.gemini.config import DEFAULT_MODEL as GEMINI_DEFAULT_MODEL
from shinxbot_plugins.gemini.config import default_config as gemini_default_config
from shinxbot_plugins.gemini.config import parse_settings as parse_gemini_settings
from shinxbot_plugins.gemini.config import prompt_text
from shinxbot_plugins.gemini.helpers import apply_black_list as gemini_black_list
from shinxbot_plugins.gemini.helpers import (
    decode_base64_image,
    estimate_contents_tokens,
    find_first_image,
    sniff_image_mime,
)
from shinxbot_plugins.gemini.plugin import HELP_MSG as GEMINI_HELP_MSG
from shinxbot_plugins.gemini.plugin import HELP_TEXT as GEMINI_HELP_TEXT
from shinxbot_plugins.gemini.plugin import NO_KEY_MESSAGE as GEMINI_NO_KEY_MESSAGE
from shinxbot_plugins.openai import PLUGIN as OpenAIPlugin
from shinxbot_plugins.openai.config import DEFAULT_MODEL as OPENAI_DEFAULT_MODEL
from shinxbot_plugins.openai.config import (
    DEFAULT_SUMMARY_PROMPT,
)
from shinxbot_plugins.openai.config import parse_settings as parse_openai_settings
from shinxbot_plugins.openai.formatting import (
    apply_black_list,
    simplify_cq,
    simplify_cq_extended,
)
from shinxbot_plugins.openai.plugin import HELP_TEXT as OPENAI_HELP_TEXT
from shinxbot_plugins.openai.plugin import NO_AVAILABLE_KEY

OP_UID = 10001
BOT_QQ = 10000
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=8)))
STAMP = "2026-01-02_03-04-05"

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 16
WEBP_BYTES = b"RIFF" + (16).to_bytes(4, "little") + b"WEBP" + b"VP8 " + b"\x00" * 8


# --------------------------------------------------------------------- fakes
class FakeLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def info(self, message: str) -> None:
        self.records.append(("info", str(message)))

    def warning(self, message: str) -> None:
        self.records.append(("warning", str(message)))

    warn = warning

    def error(self, message: str) -> None:
        self.records.append(("error", str(message)))

    def all_text(self) -> str:
        return "\n".join(text for _, text in self.records)


class FakeBot:
    def __init__(self) -> None:
        self.qq = BOT_QQ
        self.ops = {OP_UID}
        self.sent: list[tuple[str, MsgMeta]] = []
        self.calls: list[tuple[str, Any]] = []
        self.stranger_names: dict[int, str] = {}
        self.action_handlers: dict[str, Any] = {}
        self._next_id = 5000

    def is_op(self, user_id: int) -> bool:
        return int(user_id) in self.ops

    async def send(self, text: str, meta: MsgMeta) -> Any:
        cleaned = trim(text)
        if not cleaned:
            return {"data": {"message_id": 0}}
        self.sent.append((cleaned, meta))
        return {"status": "ok", "retcode": 0, "data": {"message_id": 0}}

    async def call(self, action: str, payload: Any = None) -> Any:
        payload = copy.deepcopy(payload)
        self.calls.append((action, payload))
        handler = self.action_handlers.get(action)
        if handler is not None:
            result = handler(payload or {})
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, BaseException):
                raise result
            return result
        if action == "get_stranger_info":
            uid = int((payload or {}).get("user_id", 0))
            return {
                "status": "ok",
                "retcode": 0,
                "data": {"user_id": uid, "nickname": self.stranger_names.get(uid, f"user{uid}")},
            }
        if action == "get_msg":
            return {"status": "ok", "retcode": 0, "data": {}}
        self._next_id += 1
        return {"status": "ok", "retcode": 0, "data": {"message_id": self._next_id}}

    async def get(self, action: str, payload: Any = None) -> Any:
        return await self.call(action, payload)

    async def get_stranger_name(self, user_id: int) -> str:
        return self.stranger_names.get(int(user_id), f"user{int(user_id)}")

    def last_text(self) -> str:
        return self.sent[-1][0]

    def texts(self) -> list[str]:
        return [text for text, _ in self.sent]

    def clear_sent(self) -> None:
        self.sent.clear()


class FakeHTTP:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.responses: list[Any] = []
        self.downloads: dict[str, Any] = {}
        self.download_requests: list[dict[str, Any]] = []

    async def post(
        self,
        url: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
        use_proxy: bool = False,
        timeout: float | None = None,
    ) -> str:
        request = {
            "url": url,
            "json": copy.deepcopy(json),
            "headers": dict(headers or {}),
            "use_proxy": use_proxy,
            "timeout": timeout,
        }
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("unexpected HTTP POST to " + url)
        item = self.responses.pop(0)
        if callable(item):
            item = item(request)
            if inspect.isawaitable(item):
                item = await item
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, (dict, list)):
            return jsonlib.dumps(item, ensure_ascii=False)
        return item

    async def get(self, url: str, **kwargs: Any) -> str:
        raise AssertionError("unexpected HTTP GET to " + url)

    async def download(
        self,
        url: str,
        destination: Any,
        *,
        headers: dict[str, str] | None = None,
        use_proxy: bool = False,
        timeout: float | None = None,
    ) -> Path:
        self.download_requests.append({"url": url, "use_proxy": use_proxy})
        if url not in self.downloads:
            raise AssertionError("unexpected HTTP download: " + url)
        item = self.downloads[url]
        if isinstance(item, BaseException):
            raise item
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item)
        return path


class FakeCtx:
    """Minimal stand-in for PluginContext with identical path/config helpers."""

    def __init__(self, root: Path, name: str) -> None:
        self.name = name
        self.root = root
        self.config_dir = root / "config" / "plugins" / name
        self.data_dir = root / "data" / "plugins" / name
        self.resource_root = root / "resource"
        self.resource_dir = self.resource_root / name
        self.download_dir = self.resource_root / "download"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.bot = FakeBot()
        self.http = FakeHTTP()
        self.logger = FakeLogger()

    def config_path(self, *parts: str) -> Path:
        return self.config_dir.joinpath(*parts)

    def data_path(self, *parts: str) -> Path:
        return self.data_dir.joinpath(*parts)

    def load_config(self, default: Any, filename: str = "config.json") -> Any:
        return read_json(self.config_dir / filename, default, create_default=True)

    def save_config(self, data: Any, filename: str = "config.json", *, pretty: bool = True) -> None:
        write_json(self.config_dir / filename, data, pretty=pretty)

    def load_data(self, filename: str, default: Any = None, *, create: bool = False) -> Any:
        return read_json(self.data_dir / filename, default, create_default=create)

    def save_data(self, filename: str, data: Any, *, pretty: bool = True) -> None:
        write_json(self.data_dir / filename, data, pretty=pretty)

    def backup_add(self, *args: Any, **kwargs: Any) -> None:
        return None

    def progress_register(self, *args: Any, **kwargs: Any) -> Any:
        return None

    def progress_unregister(self, *args: Any, **kwargs: Any) -> None:
        return None


# ------------------------------------------------------------------- helpers
def private_meta(uid: int = 20001, mid: int = 1) -> MsgMeta:
    return MsgMeta("private", uid, 0, mid)


def group_meta(gid: int = 30001, uid: int = 20001, mid: int = 2) -> MsgMeta:
    return MsgMeta("group", uid, gid, mid)


def make_message(text: str, meta: MsgMeta) -> Message:
    return Message(text=text, meta=meta, segments=[], raw={}, raw_message=text)


async def deliver(plugin: Plugin, text: str, meta: MsgMeta) -> None:
    await plugin.on_message(make_message(text, meta), meta)


def openai_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "base_url": "https://mock.openai.test",
        "model": "gpt-test",
        "keys": ["sk-test-key-123456"],
        "mode": ["a1", "a2"],
        "a1": [{"role": "system", "content": "sys a1"}],
        "a2": [{"role": "system", "content": "sys a2"}],
        "black_list": [],
        "compress_summary_prompt": "SUMMARY PLEASE",
        "compress_recent_rounds": 2,
        "MAX_TOKEN": 4000,
        "MAX_REPLY": 700,
        "RED_LINE": 1000,
        "timeout": 30,
        "custom_extra": "keep-me",
    }
    config.update(overrides)
    return config


def gemini_config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "base_url": "https://gemini.mock.test",
        "model": "gemini-test",
        "vision_model": "gemini-vision-test",
        "keys": ["gemini-fake-key-AAAA"],
        "mode": ["default"],
        "modes": {"default": []},
        "black_list": [],
        "timeout": 25,
    }
    config.update(overrides)
    return config


def openai_response(
    content: Any = "hello!",
    *,
    finish: str | None = None,
    usage: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    response: dict[str, Any] = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish,
            }
        ],
        "usage": usage
        if usage is not None
        else {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }
    response.update(extra)
    return response


def gemini_response(text: str = "hi there", *, finish: str = "STOP") -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": text}]},
                "finishReason": finish,
                "index": 0,
            }
        ]
    }


async def make_openai(root: Path, config: dict[str, Any] | None = None):
    ctx = FakeCtx(root, "openai")
    if config is not None:
        write_json(ctx.config_dir / "openai.json", config, pretty=True)
    plugin = OpenAIPlugin(ctx)
    await plugin.setup()
    return plugin, ctx


async def make_gemini(root: Path, config: dict[str, Any] | None = None):
    ctx = FakeCtx(root, "gemini")
    if config is not None:
        write_json(ctx.config_dir / "gemini.json", config, pretty=True)
    plugin = GeminiPlugin(ctx)
    await plugin.setup()
    return plugin, ctx


def seed_openai_session(
    plugin: OpenAIPlugin,
    sid: int,
    history: list[dict[str, Any]] | None = None,
    *,
    pre_prompt: str = "a1",
    prompt_tokens: int = 0,
) -> Any:
    session = plugin._ensure_session(sid)
    session.history = copy.deepcopy(history or [])
    session.pre_prompt = pre_prompt
    session.last_prompt_tokens = prompt_tokens
    return session


def turns(count: int) -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = []
    for index in range(1, count + 1):
        history.append({"role": "user", "content": f"u{index}"})
        history.append({"role": "assistant", "content": f"a{index}"})
    return history


def all_texts(plugin_or_ctx: Any) -> str:
    return "\n".join(plugin_or_ctx.bot.texts())


# ===================================================================== OpenAI
def test_ai_plugins_export_plugin_classes() -> None:
    assert issubclass(OpenAIPlugin, Plugin)
    assert issubclass(GeminiPlugin, Plugin)
    assert OpenAIPlugin.name == "openai"
    assert GeminiPlugin.name == "gemini"
    assert OpenAIPlugin.kind == "function"
    assert GeminiPlugin.kind == "function"


@pytest.mark.asyncio
async def test_openai_creates_default_config(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path)
    config_file = ctx.config_dir / "openai.json"
    assert config_file.is_file()
    data = jsonlib.loads(config_file.read_text(encoding="utf-8"))
    assert data["keys"] == [""]
    assert data["mode"] == ["default"]
    assert data["default"] == [{"role": "system", "content": "You are a helpful assistant."}]
    assert data["base_url"] == "https://api.openai.com"
    assert data["model"] == OPENAI_DEFAULT_MODEL == "gpt-4o-mini"
    assert data["MAX_TOKEN"] == 4000
    assert data["MAX_REPLY"] == 700
    assert data["RED_LINE"] == 1000
    assert data["compress_recent_rounds"] == 10
    assert data["compress_summary_prompt"] == DEFAULT_SUMMARY_PROMPT
    assert data["black_list"] == ["股票"]
    assert data["timeout"] == 120.0
    assert (ctx.data_dir / "gpt3_5").is_dir()
    assert plugin._settings.usable_keys == []
    assert plugin._settings.default_prompt == "default"
    assert plugin._settings.mode_prompts["default"] == [
        {"role": "system", "content": "You are a helpful assistant."}
    ]


@pytest.mark.asyncio
async def test_openai_legacy_config_defaults_and_modes(tmp_path: Path) -> None:
    legacy = {
        "keys": ["legacy-key"],
        "mode": ["default"],
        "default": [{"role": "system", "content": "S"}],
    }
    plugin, ctx = await make_openai(tmp_path / "legacy", legacy)
    settings = plugin._settings
    assert settings.base_url == "https://api.openai.com"
    assert settings.model == OPENAI_DEFAULT_MODEL
    assert settings.max_token == 4000
    assert settings.max_reply == 700
    assert settings.red_line == 1000
    assert settings.compress_recent_rounds == 10
    assert settings.compress_summary_prompt == ""
    assert settings.timeout == 120.0
    assert settings.usable_keys == ["legacy-key"]

    modes_map = {
        "keys": [],
        "mode": "m1",
        "modes": {"m1": [{"role": "system", "content": "from map"}]},
    }
    mapped = parse_openai_settings(modes_map)
    assert mapped.modes == ["m1"]
    assert mapped.default_prompt == "m1"
    assert mapped.mode_prompts["m1"] == [{"role": "system", "content": "from map"}]
    assert mapped.usable_keys == []

    # Malformed field types fall back gracefully.
    broken = parse_openai_settings(
        {
            "keys": {"not": "a list"},
            "mode": [],
            "black_list": "nope",
            "MAX_TOKEN": "abc",
            "compress_recent_rounds": 0,
            "base_url": "",
            "model": 123,
        }
    )
    assert broken.keys == []
    assert broken.modes == ["default"]
    assert broken.mode_prompts == {"default": []}
    assert broken.black_list == []
    assert broken.max_token == 4000
    assert broken.compress_recent_rounds == 1
    assert broken.base_url == "https://api.openai.com"
    assert broken.model == OPENAI_DEFAULT_MODEL
    # Lowercase aliases are accepted too.
    aliased = parse_openai_settings(
        {"keys": ["k"], "max_token": 1234, "max_reply": 56, "red_line": 78}
    )
    assert (aliased.max_token, aliased.max_reply, aliased.red_line) == (1234, 56, 78)
    # Empty mode prompts are accepted without injecting a null message.
    assert parse_openai_settings({"mode": ["x"], "x": None}).mode_prompts == {"x": []}

    # Corrupt JSON on disk must not crash setup and must not be overwritten.
    corrupt_root = tmp_path / "corrupt"
    corrupt_ctx = FakeCtx(corrupt_root, "openai")
    corrupt_file = corrupt_ctx.config_dir / "openai.json"
    corrupt_file.write_text("{not valid json", encoding="utf-8")
    corrupt_plugin = OpenAIPlugin(corrupt_ctx)
    await corrupt_plugin.setup()
    assert corrupt_plugin._settings.model == OPENAI_DEFAULT_MODEL
    assert corrupt_file.read_text(encoding="utf-8") == "{not valid json"
    assert any(level == "error" for level, _ in corrupt_ctx.logger.records)


@pytest.mark.asyncio
async def test_openai_no_key_test_echo_and_help(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config(keys=[""]))
    meta = private_meta()
    await deliver(plugin, ".ai hello", meta)
    assert ctx.bot.last_text() == NO_AVAILABLE_KEY == "No avaliable key!"
    assert ctx.http.requests == []
    await deliver(plugin, ".ai.compress", meta)
    assert ctx.bot.last_text() == NO_AVAILABLE_KEY
    await deliver(plugin, ".ai.test 原样返回", meta)
    assert ctx.bot.last_text() == ".test 原样返回"
    assert ctx.http.requests == []
    await deliver(plugin, ".ai.status", meta)
    status = ctx.bot.last_text()
    assert status.startswith("current ai status:\nmodel: gpt-test\nmode: a1\n")
    assert "last api prompt_tokens: 0" in status
    assert "history message count: 0" in status
    assert await plugin.help(None) == OPENAI_HELP_TEXT
    assert OPENAI_HELP_TEXT.startswith("OpenAI GPT-3.5：使用 .ai [内容] 开始对话\n指令列表：\n")
    assert ".ai.arc restore [编号/文件名] - 从归档中恢复上下文" in OPENAI_HELP_TEXT
    assert OPENAI_HELP_TEXT.endswith("权限说明：归档与恢复功能在群聊中需 OP权限，私聊可直接使用。")
    # Non-trigger messages are ignored.
    sent_before = len(ctx.bot.sent)
    await deliver(plugin, "hello .ai ignored", meta)
    await deliver(plugin, ".gem hi", meta)
    assert len(ctx.bot.sent) == sent_before


def test_openai_black_list_rules() -> None:
    assert apply_black_list("hello stock world", ["stock"]) == (
        "hello __ world\n(QAQ 响应被过滤了)"
    )
    # ASCII words only match on ASCII word boundaries (C++ std::regex \b), but
    # the C++ "filtered" flag is still set on the raw substring match, so the
    # notice is appended even when no replacement happened.
    assert apply_black_list("stockholder", ["stock"]) == ("stockholder\n(QAQ 响应被过滤了)")
    assert apply_black_list("我爱股票啊", ["股票"]) == "我爱__啊\n(QAQ 响应被过滤了)"
    assert apply_black_list("plain text", ["股票"]) == "plain text"
    assert apply_black_list("plain text", []) == "plain text"
    assert apply_black_list("aa bb", ["", "aa", "bb"]) == "__ __\n(QAQ 响应被过滤了)"
    assert apply_black_list("x", ["x"]) == "__\n(QAQ 响应被过滤了)"
    # Under ECMAScript/ASCII word rules a non-ASCII character is a boundary, so
    # "stock股票" is replaced; the notice is appended either way.
    assert apply_black_list("stock股票", ["stock"]) == "__股票\n(QAQ 响应被过滤了)"


@pytest.mark.asyncio
async def test_openai_black_list_applies_to_commands_and_output(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config(black_list=["股票", "secret"]))
    meta = private_meta()
    await deliver(plugin, ".ai.test 买股票", meta)
    assert ctx.bot.last_text() == ".test 买__\n(QAQ 响应被过滤了)"
    assert ctx.http.requests == []

    # Input is filtered before it reaches the model; output is filtered too.
    ctx.http.responses.append(openai_response("这只股票有 secret 信息"))
    await deliver(plugin, ".ai 请问股票如何", meta)
    content = ctx.http.requests[-1]["json"]["messages"][-1]["content"]
    assert "请问__如何\n(QAQ 响应被过滤了)" in content
    reply = ctx.bot.last_text()
    assert reply.startswith("[CQ:reply,id=1] ")
    assert "这只__有 __ 信息\n(QAQ 响应被过滤了)" in reply
    sid = (20001 << 1) | 1
    saved = read_json(ctx.data_path("gpt3_5", f"{sid}.json"), {})
    assert saved["history"][-1]["content"].endswith("(QAQ 响应被过滤了)")


@pytest.mark.asyncio
async def test_openai_chat_flow_and_persistence(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config())
    plugin._clock = lambda: FIXED_NOW
    ctx.http.responses.append(
        openai_response(
            "Hello back",
            usage={"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19},
        )
    )
    meta = private_meta(20001, 777)
    await deliver(plugin, ".ai 你好", meta)

    assert [(text, m) for text, m in ctx.bot.sent] == [("[CQ:reply,id=777] Hello back", meta)]
    assert len(ctx.http.requests) == 1
    request = ctx.http.requests[0]
    assert request["url"] == "https://mock.openai.test/v1/chat/completions"
    assert request["headers"] == {
        "Content-Type": "application/json",
        "Authorization": "Bearer sk-test-key-123456",
    }
    assert request["use_proxy"] is True
    assert request["timeout"] == 30.0
    payload = request["json"]
    assert payload["model"] == "gpt-test"
    assert payload["temperature"] == 0.7
    assert payload["max_tokens"] == 700
    expect_user = "[User: 20001 (user20001)] [Time: 2026/01/02 03:04:05] 正文：你好"
    assert payload["messages"] == [
        {"role": "system", "content": "sys a1"},
        {"role": "user", "content": expect_user},
    ]

    sid = (20001 << 1) | 1
    history_file = ctx.data_dir / "gpt3_5" / f"{sid}.json"
    saved = read_json(history_file, {})
    assert saved == {
        "pre_prompt": "a1",
        "history": [
            {"role": "user", "content": expect_user},
            {"role": "assistant", "content": "Hello back"},
        ],
    }

    ctx.bot.clear_sent()
    await deliver(plugin, ".ai.status", meta)
    status = ctx.bot.last_text()
    assert "model: gpt-test" in status
    assert "mode: a1" in status
    assert "compress threshold (MAX_TOKEN-RED_LINE): 3000" in status
    assert "trim threshold (MAX_TOKEN-MAX_REPLY): 3300" in status
    assert "last api prompt_tokens: 12" in status
    assert "last api completion_tokens: 7" in status
    assert "last api total_tokens: 19" in status
    assert "history message count: 2" in status
    assert "context will be conpressed when prompt_tokens > trim threshold" in status

    # Second turn carries the previous history.
    ctx.http.responses.append(
        openai_response(
            "Second",
            usage={"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
        )
    )
    await deliver(plugin, ".ai again", meta)
    payload2 = ctx.http.requests[-1]["json"]
    assert [item["role"] for item in payload2["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert payload2["messages"][1]["content"] == expect_user
    assert payload2["messages"][2] == {"role": "assistant", "content": "Hello back"}
    assert payload2["messages"][3]["content"].endswith("正文：again")
    saved2 = read_json(history_file, {})
    assert len(saved2["history"]) == 4
    assert saved2["history"][-1] == {"role": "assistant", "content": "Second"}

    # Group sessions use group_id << 1 and are stored separately.
    ctx.http.responses.append(openai_response("GroupReply"))
    gmeta = group_meta(30001, 20002, 888)
    await deliver(plugin, ".ai 群聊", gmeta)
    assert ctx.bot.last_text() == "[CQ:reply,id=888] GroupReply"
    group_payload = ctx.http.requests[-1]["json"]
    assert group_payload["messages"][-1]["content"] == (
        "[User: 20002 (user20002)] [Time: 2026/01/02 03:04:05] 正文：群聊"
    )
    group_file = ctx.data_dir / "gpt3_5" / f"{30001 << 1}.json"
    assert group_file.is_file()
    assert len(read_json(group_file, {})["history"]) == 2
    assert len(read_json(history_file, {})["history"]) == 4

    # `.ai` without a separating space is still the same trigger (C++ quirk).
    ctx.http.responses.append(openai_response("NoSpace"))
    await deliver(plugin, ".ai你好", meta)
    assert ctx.http.requests[-1]["json"]["messages"][-1]["content"].endswith("正文：你好")


@pytest.mark.asyncio
async def test_openai_change_mode_and_reset(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config())
    plugin._clock = lambda: FIXED_NOW
    sid = (20001 << 1) | 1
    private = private_meta()
    seed_openai_session(plugin, sid, turns(2), pre_prompt="a2")

    await deliver(plugin, ".ai.reset", private)
    assert ctx.bot.last_text() == "reset done."
    session = plugin._sessions[sid]
    assert session.history == []
    assert session.pre_prompt == "a2"
    saved = read_json(ctx.data_path("gpt3_5", f"{sid}.json"), {})
    assert saved == {"pre_prompt": "a2", "history": []}

    seed_openai_session(plugin, sid, turns(2), pre_prompt="a2")
    await deliver(plugin, ".ai.change a1", private)
    assert ctx.bot.last_text() == "change done."
    assert plugin._sessions[sid].history == []
    assert plugin._sessions[sid].pre_prompt == "a1"
    saved = read_json(ctx.data_path("gpt3_5", f"{sid}.json"), {})
    assert saved == {"pre_prompt": "a1", "history": []}

    await deliver(plugin, ".ai.change nope", private)
    assert ctx.bot.last_text() == "avaliable modes: a1 a2"
    assert plugin._sessions[sid].pre_prompt == "a1"

    group = group_meta(30001, 20001, 5)
    await deliver(plugin, ".ai.change a2", group)
    assert ctx.bot.last_text() == "Not on op list."
    op_group = group_meta(30001, OP_UID, 6)
    await deliver(plugin, ".ai.change a2", op_group)
    assert ctx.bot.last_text() == "change done."
    gsid = 30001 << 1
    assert plugin._sessions[gsid].pre_prompt == "a2"
    assert read_json(ctx.data_path("gpt3_5", f"{gsid}.json"), {})["pre_prompt"] == "a2"

    # After choosing a2 the next chat request uses the a2 prompt; reset keeps mode.
    ctx.http.responses.append(openai_response("ok"))
    await deliver(plugin, ".ai hi", private)
    assert ctx.http.requests[-1]["json"]["messages"][0] == {
        "role": "system",
        "content": "sys a1",
    }
    ctx.http.responses.append(openai_response("ok2"))
    await deliver(plugin, ".ai.change a2", private)
    ctx.http.responses.append(openai_response("ok3"))
    await deliver(plugin, ".ai hi", private)
    assert ctx.http.requests[-1]["json"]["messages"][0] == {
        "role": "system",
        "content": "sys a2",
    }
    await deliver(plugin, ".ai.reset extra", private)
    assert ctx.bot.last_text() == "reset done."
    assert plugin._sessions[sid].pre_prompt == "a2"


@pytest.mark.asyncio
async def test_openai_sw_debug_set_and_status(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config())
    plugin._clock = lambda: FIXED_NOW
    private = private_meta()
    for command in (".ai.sw", ".ai.debug", ".ai.set reply 800"):
        await deliver(plugin, command, private)
        assert ctx.bot.last_text() == "Not on op list."

    op = private_meta(OP_UID, 50)
    await deliver(plugin, ".ai.sw 维护中", op)
    assert ctx.bot.last_text() == "is_open: 0"  # std::to_string(bool) in C++
    await deliver(plugin, ".ai hello", private)
    assert ctx.bot.last_text() == "已关闭。维护中"
    assert ctx.http.requests == []
    await deliver(plugin, ".ai.compress", private)
    assert ctx.bot.last_text() == "已关闭。维护中"
    await deliver(plugin, ".ai.status", private)
    assert ctx.bot.last_text().startswith("current ai status:")
    await deliver(plugin, ".ai.sw", op)
    assert ctx.bot.last_text() == "is_open: 1"
    ctx.http.responses.append(openai_response("open again"))
    await deliver(plugin, ".ai hello", private)
    assert ctx.bot.last_text() == "[CQ:reply,id=1] open again"

    await deliver(plugin, ".ai.debug", op)
    assert ctx.bot.last_text() == "is_debug: 1"
    await deliver(plugin, ".ai.debug", op)
    assert ctx.bot.last_text() == "is_debug: 0"

    await deliver(plugin, ".ai.set reply 800", op)
    assert ctx.bot.last_text() == "set MAX_REPLY to 800"
    config_file = ctx.config_dir / "openai.json"
    saved = jsonlib.loads(config_file.read_text(encoding="utf-8"))
    assert saved["MAX_REPLY"] == 800
    assert saved["MAX_TOKEN"] == 4000
    assert saved["base_url"] == "https://mock.openai.test"
    assert saved["model"] == "gpt-test"
    assert saved["keys"] == ["sk-test-key-123456"]
    assert saved["a1"] == [{"role": "system", "content": "sys a1"}]
    assert saved["a2"] == [{"role": "system", "content": "sys a2"}]
    assert saved["custom_extra"] == "keep-me"

    await deliver(plugin, ".ai.set token 5000", op)
    assert ctx.bot.last_text() == "set MAX_TOKEN to 5000"
    await deliver(plugin, ".ai.set red 1200", op)
    assert ctx.bot.last_text() == "set RED_LINE to 1200"
    await deliver(plugin, ".ai.set compress 3", op)
    assert ctx.bot.last_text() == "set compress_recent_rounds to 3"
    await deliver(plugin, ".ai.set compress 0", op)
    assert ctx.bot.last_text() == "compress rounds must be >= 1"
    assert plugin._settings.compress_recent_rounds == 3
    await deliver(plugin, ".ai.set bogus 1", op)
    assert ctx.bot.last_text() == "Unknown type"
    await deliver(plugin, ".ai.set reply", op)
    assert ctx.bot.last_text() == "Unknown type"
    await deliver(plugin, ".ai.set reply abc", op)
    assert ctx.bot.last_text() == "Unknown type"
    await deliver(plugin, ".ai.set reply 900xyz", op)
    assert ctx.bot.last_text() == "set MAX_REPLY to 900"
    assert plugin._settings.max_reply == 900

    await deliver(plugin, ".ai.status", private)
    status = ctx.bot.last_text()
    assert "MAX_TOKEN: 5000" in status
    assert "MAX_REPLY: 900" in status
    assert "RED_LINE: 1200" in status
    assert "compress keep rounds: 3" in status
    assert "compress keep messages: 6" in status
    assert "compress threshold (MAX_TOKEN-RED_LINE): 3800" in status
    assert "trim threshold (MAX_TOKEN-MAX_REPLY): 4100" in status
    saved = jsonlib.loads(config_file.read_text(encoding="utf-8"))
    assert (saved["MAX_TOKEN"], saved["MAX_REPLY"], saved["RED_LINE"]) == (5000, 900, 1200)
    assert saved["compress_recent_rounds"] == 3


@pytest.mark.asyncio
async def test_openai_quoted_message_and_delete_flow(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config())
    plugin._clock = lambda: FIXED_NOW
    ctx.bot.action_handlers["get_msg"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {
            "message": [
                {"type": "text", "data": {"text": "原文"}},
                {"type": "image", "data": {"file": "x.png"}},
            ],
            "sender": {"nickname": "Alice", "user_id": 12345},
        },
    }
    ctx.http.responses.append(openai_response("答"))
    meta = private_meta(20001, 42)
    await deliver(plugin, "[CQ:reply,id=9001] .ai 解释一下", meta)
    content = ctx.http.requests[0]["json"]["messages"][-1]["content"]
    assert content == (
        "[User: 20001 (user20001)] [Time: 2026/01/02 03:04:05] "
        "[CQ:reply,id=9001] 引用聊天记录：[Alice(12345)]：原文[CQ:image,file=x.png] 正文：解释一下"
    )

    # Failure / empty-content templates from the C++ plugin.
    ctx.bot.action_handlers["get_msg"] = lambda payload: {"status": "failed", "retcode": 1}
    assert await plugin._get_quoted_content(1) == "[Failed to fetch message]"
    ctx.bot.action_handlers["get_msg"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"sender": {"nickname": "N", "user_id": 1}},
    }
    assert await plugin._get_quoted_content(1) == "[Empty message content]"
    ctx.bot.action_handlers["get_msg"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"message": "无昵称消息"},
    }
    assert await plugin._get_quoted_content(1) == "[Unknown]：无昵称消息"
    ctx.bot.action_handlers["get_msg"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"message": "m", "sender": {"nickname": "零号", "user_id": 0}},
    }
    assert await plugin._get_quoted_content(1) == "[零号]：m"

    # "你说的话我不喜欢" deletes the referenced message only if the bot sent it.
    ctx.bot.calls.clear()
    ctx.bot.action_handlers["get_msg"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"sender": {"user_id": BOT_QQ}},
    }
    sent_before = len(ctx.bot.sent)
    await deliver(plugin, "[CQ:reply,id=9001] 你说的话我不喜欢", private_meta(20001, 43))
    assert ("delete_msg", {"message_id": 9001}) in ctx.bot.calls
    assert len(ctx.bot.sent) == sent_before

    ctx.bot.calls.clear()
    ctx.bot.action_handlers["get_msg"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"sender": {"user_id": 12345}},
    }
    await deliver(plugin, "[CQ:reply,id=9001] 你说的话我不喜欢", private_meta(20001, 44))
    assert "delete_msg" not in [action for action, _ in ctx.bot.calls]

    ctx.bot.calls.clear()
    await deliver(plugin, "你说的话我不喜欢", private_meta(20001, 45))
    assert ctx.bot.calls == []


@pytest.mark.asyncio
async def test_openai_forward_extraction(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config())

    def on_forward(payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("id") == "inner":
            return {
                "status": "ok",
                "retcode": 0,
                "data": {
                    "messages": [
                        {"sender": {"nickname": "Inner", "user_id": 44}, "message": "内部"}
                    ]
                },
            }
        return {
            "status": "ok",
            "retcode": 0,
            "data": {
                "messages": [
                    {
                        "sender": {"nickname": "Bob", "user_id": 222},
                        "message": [
                            {"type": "text", "data": {"text": "第一行\n第二行"}},
                            {"type": "image", "data": {"file": "i"}},
                            {"type": "reply", "data": {"id": "1"}},
                        ],
                    },
                    {
                        "sender": {"nickname": "Ann"},
                        "content": "纯文本 [CQ:at,qq=1]",
                    },
                    {
                        "sender": {"nickname": "Nested", "user_id": 55},
                        "message": "[CQ:forward,id=inner]",
                    },
                    {"no_sender": True, "message": "dropped"},
                    "not-a-dict",
                ]
            },
        }

    ctx.bot.action_handlers["get_forward_msg"] = on_forward
    ctx.bot.action_handlers["get_msg"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"message": "[CQ:forward,id=outer]", "sender": {"nickname": "X", "user_id": 1}},
    }
    result = await plugin._get_quoted_content(100)
    assert result == (
        "合并转发记录:[Bob(222)]：第一行 第二行[图片][回复][Ann]：纯文本 [@某人]\n[Inner(44)]：内部"
    )

    # Nested forward failure template.
    ctx.bot.action_handlers["get_forward_msg"] = lambda payload: {"status": "failed", "retcode": 1}
    assert await plugin._get_quoted_content(100) == "[Failed to fetch forward message]"

    # Raw inline forward JSON inside a CQ code (&#91; etc. encoded).
    raw = jsonlib.dumps(
        [{"sender": {"nickname": "C", "user_id": 3}, "message": "hi [CQ:image,file=x]"}],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    ctx.bot.action_handlers["get_msg"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"message": f"[CQ:forward,content={cq_encode(raw)}]"},
    }
    assert await plugin._get_quoted_content(101) == "合并转发记录:[C(3)]：hi [图片]"

    # Depth limits and pure helpers.
    assert await plugin._get_quoted_content(1, depth=6) == "...(too deep)"
    assert await plugin._expand_forward_content("x", 11) == "...(too deep)"
    assert simplify_cq("a[CQ:image,file=x][CQ:at,qq=1][CQ:video,file=v]") == "a[图片][@某人][video]"
    assert (
        simplify_cq_extended("a[CQ:image,file=x][CQ:reply,id=1][CQ:video,file=v][CQ:at,qq=1]")
        == "a[图片][回复][视频][@某人]"
    )


@pytest.mark.asyncio
async def test_openai_api_errors_templates_and_redaction(tmp_path: Path) -> None:
    key = "sk-secret-key-999"
    plugin, ctx = await make_openai(tmp_path, openai_config(keys=[key]))
    plugin._clock = lambda: FIXED_NOW
    meta = private_meta(20001, 11)

    ctx.http.responses.append(
        HttpRequestError("HTTP 500 for https://mock.openai.test/v1/chat/completions: boom " + key)
    )
    await deliver(plugin, ".ai hi", meta)
    assert ctx.bot.last_text().startswith("Openai ERROR: HTTP 500")
    assert key not in ctx.bot.last_text()
    assert "***" in ctx.bot.last_text()
    assert key not in ctx.logger.all_text()
    assert not ctx.data_path("gpt3_5", f"{(20001 << 1) | 1}.json").exists()
    assert plugin._busy_keys == set()
    assert plugin._active_ids == set()

    # A later turn works: locks were released after the error.
    ctx.http.responses.append(openai_response("fine"))
    await deliver(plugin, ".ai hi again", meta)
    assert ctx.bot.last_text() == "[CQ:reply,id=11] fine"

    ctx.http.responses.append({})
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "Openai ERROR: API 响应格式异常(缺少 choices)"
    ctx.http.responses.append({"choices": []})
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "Openai ERROR: API 响应格式异常(缺少 choices)"
    ctx.http.responses.append({"choices": "not a list"})
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "Openai ERROR: API 响应格式异常(缺少 choices)"

    ctx.http.responses.append(openai_response("", finish="content_filter"))
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "QAQ 响应被 OpenAI 安全策略过滤了"
    ctx.http.responses.append(openai_response("   ", finish="stop"))
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "API空返回！"
    ctx.http.responses.append(openai_response("", finish="length"))
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "API空返回！"

    ctx.http.responses.append(openai_response("partial", finish="length"))
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "[CQ:reply,id=11] partial\n(QAQ 响应因长度限制未完成)"
    ctx.http.responses.append(openai_response("partial2", finish="content_filter"))
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "[CQ:reply,id=11] partial2\n(QAQ 响应被 OpenAI 安全策略部分过滤)"
    # 200 response carrying an {"error": ...} object is handled like C++.
    ctx.http.responses.append({"error": {"message": "bad key " + key}})
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "Openai ERROR: bad key ***"
    ctx.http.responses.append({"error": {"message": "plain failure"}})
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "Openai ERROR: plain failure"

    # Invalid JSON body leads to the missing-choices template.
    ctx.http.responses.append("<html>gateway</html>")
    await deliver(plugin, ".ai x", meta)
    assert ctx.bot.last_text() == "Openai ERROR: API 响应格式异常(缺少 choices)"

    # Context-length error drops the two oldest messages and saves history.
    sid = (20001 << 1) | 1
    seed_openai_session(plugin, sid, turns(2), pre_prompt="a1")
    ctx.http.responses.append(
        HttpRequestError(
            "HTTP 400 for https://mock.openai.test/v1/chat/completions: "
            '{"error":{"message":"This model\'s maximum context length is 4097 tokens"}}'
        )
    )
    await deliver(plugin, ".ai too long", meta)
    assert ctx.bot.last_text() == (
        "Openai ERROR: history message is too long. Please try again or try .ai.reset"
    )
    assert plugin._sessions[sid].history == [
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    assert len(read_json(ctx.data_path("gpt3_5", f"{sid}.json"), {})["history"]) == 2

    # Multi-part content arrays are joined into text.
    ctx.http.responses.append(
        openai_response([{"type": "text", "text": "多段"}, {"type": "text", "text": "回复"}])
    )
    await deliver(plugin, ".ai parts", meta)
    assert ctx.bot.last_text() == "[CQ:reply,id=11] 多段回复"


@pytest.mark.asyncio
async def test_openai_compress_command_and_archive(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config(compress_recent_rounds=2))
    plugin._clock = lambda: FIXED_NOW
    sid = (20001 << 1) | 1
    meta = private_meta(20001, 21)
    seed_openai_session(plugin, sid, turns(4), pre_prompt="a1", prompt_tokens=321)

    ctx.http.responses.append(openai_response("SUMMARY"))
    await deliver(plugin, ".ai.compress", meta)
    assert ctx.bot.last_text() == "compress done."
    assert len(ctx.http.requests) == 1
    request = ctx.http.requests[0]
    assert request["url"] == "https://mock.openai.test/v1/chat/completions"
    assert request["json"]["model"] == "gpt-test"
    assert request["json"]["temperature"] == 0.3
    assert request["json"]["max_tokens"] == 700
    assert request["json"]["messages"] == [
        {"role": "system", "content": "sys a1"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "SUMMARY PLEASE"},
    ]
    session = plugin._sessions[sid]
    assert session.history == [
        {"role": "system", "content": "SUMMARY"},
        {"role": "user", "content": "u3"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "u4"},
        {"role": "assistant", "content": "a4"},
    ]
    assert session.last_prompt_tokens == 0
    assert session.pre_prompt == "a1"
    saved = read_json(ctx.data_path("gpt3_5", f"{sid}.json"), {})
    assert saved["history"] == session.history
    assert saved["pre_prompt"] == "a1"

    archive_dir = ctx.data_dir / "gpt3_5" / "backups" / str(sid)
    archives = list(archive_dir.glob("*.json"))
    assert [path.name for path in archives] == [f"{STAMP}_beforeCompress.json"]
    archived = read_json(archives[0], {})
    assert archived == {"pre_prompt": "a1", "history": turns(4)}
    assert plugin._busy_keys == set()
    assert plugin._active_ids == set()

    # Too short -> C++ error text, no HTTP request.
    before_requests = len(ctx.http.requests)
    seed_openai_session(plugin, sid, turns(1))
    await deliver(plugin, ".ai.compress", meta)
    assert ctx.bot.last_text() == "history too short to compress."
    assert len(ctx.http.requests) == before_requests

    # Summary format errors.
    seed_openai_session(plugin, sid, turns(4))
    ctx.http.responses.append({})
    await deliver(plugin, ".ai.compress", meta)
    assert ctx.bot.last_text() == "summary response format invalid"
    seed_openai_session(plugin, sid, turns(4))
    ctx.http.responses.append(openai_response("   "))
    await deliver(plugin, ".ai.compress", meta)
    assert ctx.bot.last_text() == "summary is empty"
    seed_openai_session(plugin, sid, turns(4))
    ctx.http.responses.append({"error": {"message": "quota exceeded"}})
    await deliver(plugin, ".ai.compress", meta)
    assert ctx.bot.last_text() == "quota exceeded"
    assert plugin._sessions[sid].history == turns(4)

    # Empty legacy summary prompt falls back to the built-in detailed prompt.
    plugin._settings.compress_summary_prompt = ""
    seed_openai_session(plugin, sid, turns(4))
    ctx.http.responses.append(openai_response("S2"))
    await deliver(plugin, ".ai.compress", meta)
    assert ctx.bot.last_text() == "compress done."
    assert ctx.http.requests[-1]["json"]["messages"][-1]["content"] == DEFAULT_SUMMARY_PROMPT

    # Every compression attempt archives first (even if the summary fails), and
    # archives created in the same second get increasing numeric suffixes.
    plugin._settings.compress_summary_prompt = "SUMMARY PLEASE"
    seed_openai_session(plugin, sid, turns(4))
    ctx.http.responses.append(openai_response("S3"))
    await deliver(plugin, ".ai.compress", meta)
    names = sorted(path.name for path in archive_dir.glob("*.json"))
    assert names == sorted(
        f"{STAMP}_beforeCompress{suffix}.json" for suffix in ("", "_1", "_2", "_3", "_4", "_5")
    )


@pytest.mark.asyncio
async def test_openai_compress_rounds_one_keeps_two_messages(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config(compress_recent_rounds=1))
    plugin._clock = lambda: FIXED_NOW
    sid = (20001 << 1) | 1
    meta = private_meta(20001, 22)
    seed_openai_session(plugin, sid, turns(2))
    ctx.http.responses.append(openai_response("S"))
    await deliver(plugin, ".ai.compress", meta)
    assert ctx.bot.last_text() == "compress done."
    request_messages = ctx.http.requests[0]["json"]["messages"]
    assert request_messages == [
        {"role": "system", "content": "sys a1"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "SUMMARY PLEASE"},
    ]
    assert plugin._sessions[sid].history == [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]


@pytest.mark.asyncio
async def test_openai_arc_list_restore_and_limits(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config())
    plugin._clock = lambda: FIXED_NOW
    sid = (20001 << 1) | 1
    meta = private_meta(20001, 31)
    seed_openai_session(plugin, sid, [{"role": "user", "content": "old"}], pre_prompt="a2")

    await deliver(plugin, ".ai.arc", meta)
    assert ctx.bot.last_text() == f"归档已生成: {STAMP}.json"
    backup_dir = ctx.data_dir / "gpt3_5" / "backups" / str(sid)
    first = backup_dir / f"{STAMP}.json"
    assert read_json(first, {}) == {
        "pre_prompt": "a2",
        "history": [{"role": "user", "content": "old"}],
    }
    await deliver(plugin, ".ai.arc", meta)
    assert ctx.bot.last_text() == f"归档已生成: {STAMP}_1.json"
    assert (backup_dir / f"{STAMP}_1.json").is_file()
    # Unknown subcommand still archives (C++ falls through to manual archive).
    await deliver(plugin, ".ai.arc bogus", meta)
    assert ctx.bot.last_text() == f"归档已生成: {STAMP}_2.json"
    assert ctx.http.requests == []

    # Add older archives so the listing has two pages (5 per page).
    for index in range(1, 5):
        payload = {
            "pre_prompt": "a2",
            "history": [{"role": "user", "content": f"older-{index}"}],
        }
        write_json(backup_dir / f"2025-12-3{index}_00-00-00.json", payload, pretty=True)
    total = len(list(backup_dir.glob("*.json")))
    assert total == 7
    ctx.bot.clear_sent()
    await deliver(plugin, ".ai.arc list", meta)
    listing = ctx.bot.last_text()
    lines = listing.split("\n")
    assert lines[0] == "归档列表 (第 1/2 页):"
    assert lines[1] == f"1. {STAMP}_2.json"
    assert lines[2] == f"2. {STAMP}_1.json"
    assert lines[3] == f"3. {STAMP}.json"
    # Reverse lexicographic order: '_' sorts after '.', so older dates come last.
    assert lines[4] == "4. 2025-12-34_00-00-00.json"
    assert lines[5] == "5. 2025-12-33_00-00-00.json"
    assert lines[-1] == "使用 .ai arc restore [编号/文件名] 恢复。"
    await deliver(plugin, ".ai.arc list 2", meta)
    lines2 = ctx.bot.last_text().split("\n")
    assert lines2[0] == "归档列表 (第 2/2 页):"
    assert lines2[1] == "6. 2025-12-32_00-00-00.json"
    assert lines2[2] == "7. 2025-12-31_00-00-00.json"
    await deliver(plugin, ".ai.arc list 99", meta)
    assert ctx.bot.last_text().split("\n")[0] == "归档列表 (第 2/2 页):"
    await deliver(plugin, ".ai.arc list 0", meta)
    assert ctx.bot.last_text().split("\n")[0] == "归档列表 (第 1/2 页):"
    await deliver(plugin, ".ai.arc list abc", meta)
    assert ctx.bot.last_text().split("\n")[0] == "归档列表 (第 1/2 页):"

    # Restore by index (newest first) and by filename with/without extension.
    plugin._ensure_session(sid).history = []
    plugin._ensure_session(sid).pre_prompt = "a1"
    await deliver(plugin, ".ai.arc restore 2", meta)
    assert ctx.bot.last_text() == f"归档 {STAMP}_1.json 已成功恢复。"
    assert plugin._sessions[sid].history == [{"role": "user", "content": "old"}]
    assert plugin._sessions[sid].pre_prompt == "a2"
    assert read_json(ctx.data_path("gpt3_5", f"{sid}.json"), {})["pre_prompt"] == "a2"
    await deliver(plugin, ".ai.arc restore 2025-12-31_00-00-00", meta)
    assert ctx.bot.last_text() == "归档 2025-12-31_00-00-00.json 已成功恢复。"
    assert plugin._sessions[sid].history == [{"role": "user", "content": "older-1"}]

    await deliver(plugin, ".ai.arc restore 999", meta)
    assert ctx.bot.last_text() == "找不到指定的归档文件: 999"
    await deliver(plugin, ".ai.arc restore missing", meta)
    assert ctx.bot.last_text() == "找不到指定的归档文件: missing.json"
    await deliver(plugin, ".ai.arc restore ../evil", meta)
    assert ctx.bot.last_text() == "非法的文件名格式。"
    await deliver(plugin, ".ai.arc restore a/b", meta)
    assert ctx.bot.last_text() == "非法的文件名格式。"
    await deliver(plugin, ".ai.arc restore", meta)
    assert ctx.bot.last_text() == "用法: .ai arc restore [编号/文件名]"
    (backup_dir / "broken.json").write_text("{bad", encoding="utf-8")
    await deliver(plugin, ".ai.arc restore broken", meta)
    assert ctx.bot.last_text() == "归档文件格式错误。"
    write_json(backup_dir / "incomplete.json", {"history": []}, pretty=True)
    await deliver(plugin, ".ai.arc restore incomplete", meta)
    assert ctx.bot.last_text() == "归档文件格式错误。"

    # Permissions: group requires bot OP, private is always allowed.
    group = group_meta(30001, 20001, 40)
    await deliver(plugin, ".ai.arc", group)
    assert ctx.bot.last_text() == "Not on op list."
    await deliver(plugin, ".ai.arc list", group)
    assert ctx.bot.last_text() == "Not on op list."
    op_group = group_meta(30001, OP_UID, 41)
    await deliver(plugin, ".ai.arc", op_group)
    assert ctx.bot.last_text().startswith("归档已生成: ")
    group_dir = ctx.data_dir / "gpt3_5" / "backups" / str(30001 << 1)
    assert any(group_dir.glob("*.json"))

    # Empty archive directory.
    fresh = private_meta(20009, 50)
    await deliver(plugin, ".ai.arc list", fresh)
    assert ctx.bot.last_text() == "暂无归档记录。"
    await deliver(plugin, ".ai.arc restore 1", fresh)
    assert ctx.bot.last_text() == "暂无归档记录。"

    # Full-archive guard and periodic size check.
    plugin._arc_is_full = True
    await deliver(plugin, ".ai.arc", meta)
    assert ctx.bot.last_text() == "当前归档文件过大，已暂停生成。请联系管理员"
    plugin._arc_is_full = False
    plugin._arc_check_counter = 9
    plugin._archives_total_size = lambda: 250 * 1024 * 1024  # type: ignore[method-assign]
    await deliver(plugin, ".ai.arc", meta)
    assert ctx.bot.last_text().startswith("归档已生成: ")
    assert plugin._arc_check_counter == 0
    assert plugin._arc_is_full is True
    await deliver(plugin, ".ai.arc", meta)
    assert ctx.bot.last_text() == "当前归档文件过大，已暂停生成。请联系管理员"


@pytest.mark.asyncio
async def test_openai_pre_request_auto_compress_and_trim(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config(compress_recent_rounds=1))
    plugin._clock = lambda: FIXED_NOW
    meta = private_meta(20001, 61)
    sid = (20001 << 1) | 1

    # last_prompt_tokens above MAX_TOKEN - RED_LINE triggers compression first.
    seed_openai_session(plugin, sid, turns(2), pre_prompt="a1", prompt_tokens=3500)
    ctx.http.responses.append(openai_response("SUMMARY"))
    ctx.http.responses.append(
        openai_response(
            "after compress",
            usage={"prompt_tokens": 500, "completion_tokens": 5, "total_tokens": 505},
        )
    )
    await deliver(plugin, ".ai new", meta)
    assert ctx.bot.last_text() == "[CQ:reply,id=61] after compress"
    assert len(ctx.http.requests) == 2
    assert ctx.http.requests[0]["json"]["temperature"] == 0.3
    chat_payload = ctx.http.requests[1]["json"]
    assert [item["role"] for item in chat_payload["messages"]] == [
        "system",
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert chat_payload["messages"][1] == {"role": "system", "content": "SUMMARY"}
    assert chat_payload["messages"][2] == {"role": "user", "content": "u2"}
    assert chat_payload["messages"][3] == {"role": "assistant", "content": "a2"}
    assert chat_payload["messages"][4]["content"].endswith("正文：new")
    session = plugin._sessions[sid]
    assert [item["role"] for item in session.history] == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert session.history[-1]["content"] == "after compress"
    assert session.last_prompt_tokens == 500
    archive_dir = ctx.data_dir / "gpt3_5" / "backups" / str(sid)
    assert (archive_dir / f"{STAMP}_beforeCompress.json").is_file()

    # Trim fallback when the prompt exceeds MAX_TOKEN - MAX_REPLY but compression fails.
    seed_openai_session(plugin, sid, turns(2), pre_prompt="a1", prompt_tokens=0)
    ctx.http.responses.append(
        openai_response(
            "chat only", usage={"prompt_tokens": 3500, "completion_tokens": 5, "total_tokens": 3505}
        )
    )
    ctx.http.responses.append({})  # summary fails -> fallback_trim_history
    await deliver(plugin, ".ai second", meta)
    assert ctx.bot.last_text() == "[CQ:reply,id=61] chat only"
    session = plugin._sessions[sid]
    assert session.history[0] == {"role": "user", "content": "u2"}
    assert session.history[1] == {"role": "assistant", "content": "a2"}
    assert session.history[-1] == {"role": "assistant", "content": "chat only"}
    assert len(session.history) == 4

    # prompt_tokens > MAX_TOKEN clears old history but keeps the current turn.
    seed_openai_session(plugin, sid, turns(3), pre_prompt="a1")
    ctx.http.responses.append(
        openai_response(
            "huge", usage={"prompt_tokens": 9999, "completion_tokens": 1, "total_tokens": 10000}
        )
    )
    await deliver(plugin, ".ai third", meta)
    session = plugin._sessions[sid]
    assert len(session.history) == 2
    assert session.history[0]["role"] == "user"
    assert session.history[0]["content"].endswith("正文：third")
    assert session.history[1] == {"role": "assistant", "content": "huge"}
    assert session.last_prompt_tokens == 9999


@pytest.mark.asyncio
async def test_openai_history_loading_corruption_and_reload(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config())
    plugin._clock = lambda: FIXED_NOW
    meta = private_meta(20001, 71)
    ctx.http.responses.append(openai_response("persisted"))
    await deliver(plugin, ".ai first", meta)
    sid = (20001 << 1) | 1
    history_file = ctx.data_path("gpt3_5", f"{sid}.json")
    assert history_file.is_file()

    # New instance loads the persisted history and mode.
    plugin2, ctx2 = await make_openai(tmp_path)
    assert sid in plugin2._sessions
    assert plugin2._sessions[sid].pre_prompt == "a1"
    assert len(plugin2._sessions[sid].history) == 2
    plugin2._clock = lambda: FIXED_NOW
    ctx2.http.responses.append(openai_response("continued"))
    await deliver(plugin2, ".ai second", private_meta(20001, 72))
    payload = ctx2.http.requests[-1]["json"]
    assert [item["role"] for item in payload["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert payload["messages"][2]["content"] == "persisted"
    assert len(read_json(history_file, {})["history"]) == 4

    # Corrupt/non-matching files are skipped without aborting setup.
    history_dir = ctx.data_path("gpt3_5")
    (history_dir / "123.json").write_text("{broken", encoding="utf-8")
    (history_dir / "notes.json").write_text("{}", encoding="utf-8")
    (history_dir / "456.json").write_text("[1, 2, 3]", encoding="utf-8")
    write_json(
        history_dir / "789.json",
        {"pre_prompt": "ghost", "history": [{"role": "user", "content": "old"}]},
        pretty=True,
    )
    plugin3, ctx3 = await make_openai(tmp_path)
    assert 123 not in plugin3._sessions
    assert 456 not in plugin3._sessions
    assert 789 in plugin3._sessions
    assert plugin3._sessions[789].pre_prompt == "ghost"
    assert sid in plugin3._sessions
    assert any(level == "warning" for level, _ in ctx3.logger.records)
    # Unknown stored mode -> no system prompt (never inject a null message).
    plugin3._clock = lambda: FIXED_NOW
    ctx3.http.responses.append(openai_response("ghost answer"))
    ghost_meta = private_meta((789 - 1) // 2, 73)
    await deliver(plugin3, ".ai hi", ghost_meta)
    payload = ctx3.http.requests[-1]["json"]
    assert payload["messages"][0] == {"role": "user", "content": "old"}
    assert payload["messages"][-1]["role"] == "user"
    assert payload["messages"][-1]["content"].endswith("正文：hi")
    assert all(item["role"] != "system" for item in payload["messages"])

    # reload_state re-reads config in place and keeps loaded histories.
    updated = openai_config(model="gpt-new", keys=["new-key"], MAX_TOKEN=9000, MAX_REPLY=123)
    write_json(ctx3.config_dir / "openai.json", updated, pretty=True)
    plugin3._sessions[sid].history = [{"role": "user", "content": "keep"}]
    assert await plugin3.reload_state(None) is True
    assert plugin3._settings.model == "gpt-new"
    assert plugin3._settings.usable_keys == ["new-key"]
    assert plugin3._settings.max_token == 9000
    assert plugin3._settings.max_reply == 123
    assert plugin3._sessions[sid].history == [{"role": "user", "content": "keep"}]
    # Invalid JSON makes reload fail loudly and leaves old settings active.
    (ctx3.config_dir / "openai.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError):
        await plugin3.reload_state(None)
    assert plugin3._settings.model == "gpt-new"


@pytest.mark.asyncio
async def test_openai_concurrent_key_pool_and_session_guards(tmp_path: Path) -> None:
    plugin, ctx = await make_openai(tmp_path, openai_config(keys=["key-one", "key-two"]))
    plugin._clock = lambda: FIXED_NOW
    gate = asyncio.Event()

    async def slow(_request: dict[str, Any]) -> dict[str, Any]:
        await gate.wait()
        return openai_response("slow-ok")

    ctx.http.responses = [slow, slow, slow]
    meta_a = private_meta(20001, 81)
    meta_b = private_meta(20002, 82)
    task_a = asyncio.create_task(deliver(plugin, ".ai from A", meta_a))
    for _ in range(200):
        if len(ctx.http.requests) >= 1:
            break
        await asyncio.sleep(0.005)
    assert len(ctx.http.requests) == 1
    assert ctx.http.requests[0]["headers"]["Authorization"] == "Bearer key-one"

    # Same session while active and a second key is free -> session wait message.
    await deliver(plugin, ".ai again", meta_a)
    assert ctx.bot.last_text() == "请等待该对话中上一个输入的回复。"
    assert len(ctx.http.requests) == 1

    task_b = asyncio.create_task(deliver(plugin, ".ai from B", meta_b))
    for _ in range(200):
        if len(ctx.http.requests) >= 2:
            break
        await asyncio.sleep(0.005)
    assert len(ctx.http.requests) == 2
    assert ctx.http.requests[1]["headers"]["Authorization"] == "Bearer key-two"

    # All keys busy -> "wait for other conversation" (no HTTP request).
    await deliver(plugin, ".ai C", private_meta(20003, 83))
    assert ctx.bot.last_text() == "请等待其他对话中输入的回复。"
    assert len(ctx.http.requests) == 2

    gate.set()
    await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=5)
    assert "[CQ:reply,id=81] slow-ok" in ctx.bot.texts()
    assert "[CQ:reply,id=82] slow-ok" in ctx.bot.texts()
    assert plugin._busy_keys == set()
    assert plugin._active_ids == set()
    for uid in (20001, 20002):
        sid = (uid << 1) | 1
        assert len(read_json(ctx.data_path("gpt3_5", f"{sid}.json"), {})["history"]) == 2

    # After release, both keys are free again; the cursor stayed on key-two.
    ctx.http.responses.append(openai_response("next"))
    await deliver(plugin, ".ai D", private_meta(20004, 84))
    assert ctx.http.requests[-1]["headers"]["Authorization"] == "Bearer key-two"


# ===================================================================== Gemini
@pytest.mark.asyncio
async def test_gemini_creates_default_config_and_metadata(tmp_path: Path) -> None:
    plugin, ctx = await make_gemini(tmp_path)
    config_file = ctx.config_dir / "gemini.json"
    assert config_file.is_file()
    data = jsonlib.loads(config_file.read_text(encoding="utf-8"))
    assert data == gemini_default_config()
    assert data["keys"] == [""]
    assert data["mode"] == ["default"]
    assert data["modes"] == {"default": []}
    assert data["black_list"]
    assert data["base_url"] == GEMINI_DEFAULT_BASE_URL
    assert data["model"] == GEMINI_DEFAULT_MODEL == "gemini-2.5-flash"
    assert data["vision_model"] == "gemini-2.5-flash"
    assert data["api_version"] == "v1beta"
    assert data["max_prompt_tokens"] == 30720
    assert data["max_reply_tokens"] == 2048
    assert data["max_vision_prompt_tokens"] == 12288
    assert data["max_vision_reply_tokens"] == 4096
    assert data["timeout"] == 120.0
    assert plugin._settings.usable_keys == []
    assert plugin._settings.system_instruction == ""
    assert plugin._histories == {}
    assert await plugin.help(None) == GEMINI_HELP_TEXT
    assert "gemini: MultiModal AI," in GEMINI_HELP_TEXT
    assert ".gemvi for image with text" in GEMINI_HELP_TEXT


@pytest.mark.asyncio
async def test_gemini_missing_keys_help_reset_and_ignored_messages(tmp_path: Path) -> None:
    plugin, ctx = await make_gemini(tmp_path, gemini_default_config())
    meta = private_meta(20001, 1)
    await deliver(plugin, ".gem 你好", meta)
    assert ctx.bot.last_text() == GEMINI_NO_KEY_MESSAGE
    assert "API key" in GEMINI_NO_KEY_MESSAGE
    assert ctx.http.requests == []

    await deliver(plugin, ".gemvi 描述 [CQ:image,file=a.png,url=http://img.mock/a.png]", meta)
    assert ctx.bot.last_text() == GEMINI_NO_KEY_MESSAGE
    assert ctx.http.download_requests == []
    assert ctx.http.requests == []

    await deliver(plugin, ".gemvi 描述", meta)
    assert ctx.bot.last_text() == "Picture please."
    await deliver(plugin, ".gem.help", meta)
    assert ctx.bot.last_text() == GEMINI_HELP_MSG
    assert GEMINI_HELP_MSG == (
        "Gemini by Google.\nUseage:\n.gem For text only\n.gemvi For image with text\n"
        ".gem.reset for reset histroy."
    )
    await deliver(plugin, ".gemvi.help", meta)
    assert ctx.bot.last_text() == GEMINI_HELP_MSG
    await deliver(plugin, ".gem .help", meta)
    assert ctx.bot.last_text() == GEMINI_HELP_MSG
    await deliver(plugin, ".gem.reset", meta)
    assert ctx.bot.last_text() == "clear done."
    await deliver(plugin, ".gemvi.reset", meta)
    assert ctx.bot.last_text() == "clear done."
    assert ctx.http.requests == []

    before = len(ctx.bot.sent)
    await deliver(plugin, "hello .gem ignored", meta)
    await deliver(plugin, ".ai hello", meta)
    assert len(ctx.bot.sent) == before

    # keys as a bare string and whitespace-only entries.
    string_key = parse_gemini_settings({"keys": "single-key"})
    assert string_key.usable_keys == ["single-key"]
    blank_keys = parse_gemini_settings({"keys": ["", "   "], "mode": ["default"]})
    assert blank_keys.usable_keys == []

    # Corrupt config file: fall back to defaults without overwriting.
    corrupt_ctx = FakeCtx(tmp_path / "corrupt", "gemini")
    corrupt_file = corrupt_ctx.config_dir / "gemini.json"
    corrupt_file.write_text("{oops", encoding="utf-8")
    corrupt_plugin = GeminiPlugin(corrupt_ctx)
    await corrupt_plugin.setup()
    assert corrupt_plugin._settings.model == GEMINI_DEFAULT_MODEL
    assert corrupt_file.read_text(encoding="utf-8") == "{oops"
    assert any(level == "error" for level, _ in corrupt_ctx.logger.records)


@pytest.mark.asyncio
async def test_gemini_text_chat_history_isolation_and_no_persistence(tmp_path: Path) -> None:
    plugin, ctx = await make_gemini(tmp_path, gemini_config())
    meta = private_meta(20001, 1)
    ctx.http.responses.append(gemini_response("你好呀"))
    await deliver(plugin, ".gem 你好", meta)
    assert ctx.bot.sent == [("你好呀", meta)]
    assert len(ctx.http.requests) == 1
    request = ctx.http.requests[0]
    assert request["url"] == "https://gemini.mock.test/v1beta/models/gemini-test:generateContent"
    assert "gemini-fake-key-AAAA" not in request["url"]
    assert request["headers"] == {
        "Content-Type": "application/json",
        "x-goog-api-key": "gemini-fake-key-AAAA",
    }
    assert request["use_proxy"] is True
    assert request["timeout"] == 25.0
    assert request["json"] == {
        "contents": [{"role": "user", "parts": [{"text": "[User: 20001] 你好"}]}]
    }

    ctx.http.responses.append(gemini_response("拜拜"))
    await deliver(plugin, ".gem 再见", meta)
    second = ctx.http.requests[-1]["json"]
    assert second["contents"] == [
        {"role": "user", "parts": [{"text": "[User: 20001] 你好"}]},
        {"role": "model", "parts": [{"text": "你好呀"}]},
        {"role": "user", "parts": [{"text": "[User: 20001] 再见"}]},
    ]
    assert ctx.bot.last_text() == "拜拜"

    # Another private user has an isolated history.
    other = private_meta(20002, 2)
    ctx.http.responses.append(gemini_response("hi other"))
    await deliver(plugin, ".gem hi", other)
    assert ctx.http.requests[-1]["json"]["contents"] == [
        {"role": "user", "parts": [{"text": "[User: 20002] hi"}]}
    ]
    # Same user in a group uses group_id << 1: still isolated from private history.
    group = group_meta(30001, 20001, 3)
    ctx.http.responses.append(gemini_response("hi group"))
    await deliver(plugin, ".gem group hi", group)
    assert ctx.http.requests[-1]["json"]["contents"] == [
        {"role": "user", "parts": [{"text": "[User: 20001] group hi"}]}
    ]
    assert (20001 << 1 | 1) in plugin._histories
    assert (30001 << 1) in plugin._histories

    # Reset clears only that session's history.
    await deliver(plugin, ".gem.reset", meta)
    assert ctx.bot.last_text() == "clear done."
    assert (20001 << 1 | 1) not in plugin._histories
    assert (20002 << 1 | 1) in plugin._histories
    ctx.http.responses.append(gemini_response("fresh"))
    await deliver(plugin, ".gem fresh", meta)
    assert ctx.http.requests[-1]["json"]["contents"] == [
        {"role": "user", "parts": [{"text": "[User: 20001] fresh"}]}
    ]

    # A new plugin instance starts with empty in-memory history (C++ behaviour).
    plugin2, ctx2 = await make_gemini(tmp_path)
    ctx2.http.responses.append(gemini_response("new instance"))
    await deliver(plugin2, ".gem hello", meta)
    assert ctx2.http.requests[-1]["json"]["contents"] == [
        {"role": "user", "parts": [{"text": "[User: 20001] hello"}]}
    ]


@pytest.mark.asyncio
async def test_gemini_configurable_endpoint_legacy_and_modes(tmp_path: Path) -> None:
    config = gemini_config(
        base_url="https://proxy.test/v1beta/",
        model="gemini-custom",
        vision_model="gemini-custom-vision",
        api_version="v1",
        timeout="40",
    )
    plugin, ctx = await make_gemini(tmp_path / "custom", config)
    ctx.http.responses.append(gemini_response("custom ok"))
    await deliver(plugin, ".gem hi", private_meta())
    assert ctx.http.requests[0]["url"] == (
        "https://proxy.test/v1beta/models/gemini-custom:generateContent"
    )
    assert ctx.http.requests[0]["timeout"] == 40.0
    assert plugin._build_url("gemini-custom-vision") == (
        "https://proxy.test/v1beta/models/gemini-custom-vision:generateContent"
    )
    plugin._settings.base_url = "https://proxy.test"
    assert plugin._build_url("m") == "https://proxy.test/v1/models/m:generateContent"
    assert plugin._build_url("models/m2") == "https://proxy.test/v1/models/m2:generateContent"
    plugin._settings.base_url = "https://proxy.test/custom"
    assert plugin._build_url("m3") == ("https://proxy.test/custom/v1/models/m3:generateContent")
    plugin._settings.base_url = "https://proxy.test/v1beta"
    assert plugin._build_url("m4") == ("https://proxy.test/v1beta/models/m4:generateContent")
    plugin._settings.base_url = "https://proxy.test/models"
    assert plugin._build_url("m5") == "https://proxy.test/models/m5:generateContent"

    # Legacy config (example shape) gets modern endpoint/model defaults.
    legacy = {
        "keys": ["legacy-gemini-key"],
        "mode": ["default"],
        "modes": {"default": []},
        "black_list": ["这是要屏蔽的词"],
    }
    plugin_legacy, ctx_legacy = await make_gemini(tmp_path / "legacy", legacy)
    settings = plugin_legacy._settings
    assert settings.base_url == GEMINI_DEFAULT_BASE_URL
    assert settings.model == GEMINI_DEFAULT_MODEL
    assert settings.vision_model == settings.model
    assert settings.api_version == "v1beta"
    assert settings.system_instruction == ""
    assert settings.timeout == 120.0
    ctx_legacy.http.responses.append(gemini_response("legacy ok"))
    await deliver(plugin_legacy, ".gem hi", private_meta())
    assert ctx_legacy.http.requests[0]["url"] == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    )

    # modes prompt becomes systemInstruction (flexible legacy shapes accepted).
    assert prompt_text([{"role": "system", "content": "请用文言文回答"}]) == "请用文言文回答"
    assert prompt_text({"parts": [{"text": "S1"}, {"text": "S2"}]}) == "S1\nS2"
    assert prompt_text(["A", "B"]) == "A\nB"
    assert prompt_text([]) == ""
    styled = gemini_config(
        mode=["style"],
        modes={"style": [{"role": "system", "content": "请用文言文回答"}]},
    )
    plugin_style, ctx_style = await make_gemini(tmp_path / "styled", styled)
    assert plugin_style._settings.system_instruction == "请用文言文回答"
    ctx_style.http.responses.append(gemini_response("善"))
    await deliver(plugin_style, ".gem 你好", private_meta())
    assert ctx_style.http.requests[0]["json"] == {
        "contents": [{"role": "user", "parts": [{"text": "[User: 20001] 你好"}]}],
        "systemInstruction": {"parts": [{"text": "请用文言文回答"}]},
    }

    # Legacy uppercase limit names and malformed values.
    parsed = parse_gemini_settings(
        {
            "MAX_PRO_LENGTH": 111,
            "MAX_PRO_REPLY": 22,
            "max_vision_prompt_tokens": 333,
            "MAX_PRO_VISION_REPLY": "444",
            "timeout": -1,
            "model": "  ",
            "keys": {"bad": 1},
        }
    )
    assert parsed.max_prompt_tokens == 111
    assert parsed.max_reply_tokens == 22
    assert parsed.max_vision_prompt_tokens == 333
    assert parsed.max_vision_reply_tokens == 444
    assert parsed.timeout == 120.0
    assert parsed.model == GEMINI_DEFAULT_MODEL
    assert parsed.keys == []
    assert parsed.usable_keys == []
    # A configured model is reused for vision when vision_model is absent.
    parsed_model = parse_gemini_settings({"keys": ["k"], "model": "gemini-x"})
    assert parsed_model.model == "gemini-x"
    assert parsed_model.vision_model == "gemini-x"


@pytest.mark.asyncio
async def test_gemini_key_rotation_and_redaction(tmp_path: Path) -> None:
    key_one = "key-one-xxxxxxxx"
    key_two = "key-two-yyyy"
    plugin, ctx = await make_gemini(
        tmp_path / "rr", gemini_config(keys=[" ", key_one, key_two, ""])
    )
    meta = private_meta(20001, 1)
    ctx.http.responses.extend(
        [gemini_response("one"), gemini_response("two"), gemini_response("three")]
    )
    for text in ("a", "b", "c"):
        await deliver(plugin, ".gem " + text, meta)
    headers = [request["headers"]["x-goog-api-key"] for request in ctx.http.requests]
    assert headers == [key_one, key_two, key_one]
    assert ctx.bot.texts() == ["one", "two", "three"]
    assert all(
        key_one not in request["url"] and key_two not in request["url"]
        for request in ctx.http.requests
    )

    # Retryable HTTP failure rotates to the next key and succeeds.
    plugin2, ctx2 = await make_gemini(tmp_path / "retry", gemini_config(keys=[key_one, key_two]))
    ctx2.http.responses.extend(
        [
            HttpRequestError(
                f"HTTP 429 for https://gemini.mock.test/v1beta/models/gemini-test:generateContent: "
                f"quota exceeded for {key_one}"
            ),
            gemini_response("recovered"),
        ]
    )
    await deliver(plugin2, ".gem hi", meta)
    assert ctx2.bot.last_text() == "recovered"
    assert [r["headers"]["x-goog-api-key"] for r in ctx2.http.requests] == [key_one, key_two]
    assert key_one not in all_texts(ctx2)
    assert key_one not in ctx2.logger.all_text()
    assert key_two not in ctx2.logger.all_text()
    # Cursor moved past key_two -> wraps back to key_one.
    ctx2.http.responses.append(gemini_response("third"))
    await deliver(plugin2, ".gem again", meta)
    assert ctx2.http.requests[-1]["headers"]["x-goog-api-key"] == key_one

    # All keys fail: bounded attempts, friendly status hint, no key leakage.
    plugin3, ctx3 = await make_gemini(tmp_path / "allfail", gemini_config(keys=[key_one, key_two]))
    ctx3.http.responses.extend(
        [
            HttpRequestError(f"HTTP 401 for https://gemini.mock.test/x: rejected {key_one}"),
            HttpRequestError(f"HTTP 401 for https://gemini.mock.test/x: rejected {key_two}"),
        ]
    )
    await deliver(plugin3, ".gem hi", meta)
    assert ctx3.bot.last_text() == "Gemini ERROR: API key 无效或无权限 (HTTP 401)"
    assert len(ctx3.http.requests) == 2
    for key in (key_one, key_two):
        assert key not in all_texts(ctx3)
        assert key not in ctx3.logger.all_text()
    # Failure left no history behind.
    ctx3.http.responses.append(gemini_response("after failure"))
    await deliver(plugin3, ".gem next", meta)
    assert ctx3.http.requests[-1]["json"]["contents"] == [
        {"role": "user", "parts": [{"text": "[User: 20001] next"}]}
    ]

    # Non-retryable 400 is not retried on other keys...
    plugin4, ctx4 = await make_gemini(tmp_path / "nonretry", gemini_config(keys=[key_one, key_two]))
    ctx4.http.responses.append(
        HttpRequestError("HTTP 400 for https://gemini.mock.test/x: bad request")
    )
    await deliver(plugin4, ".gem hi", meta)
    assert ctx4.bot.last_text() == "Gemini ERROR: 请求参数错误 (HTTP 400)"
    assert len(ctx4.http.requests) == 1
    # ...but a 400 API-key error does rotate.
    ctx4.http.responses.extend(
        [
            HttpRequestError(
                "HTTP 400 for https://gemini.mock.test/x: API key not valid. Please pass a valid API key."
            ),
            gemini_response("second key works"),
        ]
    )
    await deliver(plugin4, ".gem hi2", meta)
    assert ctx4.bot.last_text() == "second key works"
    # All keys invalid (Google answers 400 API key not valid): bounded rotation
    # and a specific invalid-key message instead of a generic 400 hint.
    plugin_invalid, ctx_invalid = await make_gemini(
        tmp_path / "invalidkeys", gemini_config(keys=[key_one, key_two])
    )
    ctx_invalid.http.responses.extend(
        [
            HttpRequestError(
                "HTTP 400 for https://gemini.mock.test/x: API key not valid. Please pass a valid API key."
            ),
            HttpRequestError(
                "HTTP 400 for https://gemini.mock.test/x: API key not valid. Please pass a valid API key."
            ),
        ]
    )
    await deliver(plugin_invalid, ".gem hi", meta)
    assert ctx_invalid.bot.last_text() == "Gemini ERROR: API key 无效 (HTTP 400)"
    assert len(ctx_invalid.http.requests) == 2
    assert key_one not in all_texts(ctx_invalid)
    assert key_two not in ctx_invalid.logger.all_text()
    # A later request after failures still works (no poisoned state).
    ctx_invalid.http.responses.append(gemini_response("valid again"))
    await deliver(plugin_invalid, ".gem next", meta)
    assert ctx_invalid.bot.last_text() == "valid again"
    assert len(ctx_invalid.http.requests[-1]["json"]["contents"]) == 1

    # Error objects in 200 bodies: retryable status rotates, message is redacted.
    plugin5, ctx5 = await make_gemini(tmp_path / "bodyerr", gemini_config(keys=[key_one, key_two]))
    ctx5.http.responses.extend(
        [
            {
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": f"quota for {key_one}",
                }
            },
            gemini_response("after body error"),
        ]
    )
    await deliver(plugin5, ".gem hi", meta)
    assert ctx5.bot.last_text() == "after body error"
    assert len(ctx5.http.requests) == 2
    assert key_one not in ctx5.logger.all_text()
    ctx5.http.responses.append({"error": {"code": 400, "message": f"bad request {key_one}"}})
    await deliver(plugin5, ".gem hi2", meta)
    assert ctx5.bot.last_text() == "Gemini ERROR: bad request ***"
    assert key_one not in all_texts(ctx5)

    # Unexpected transport exceptions try the next key and never leak raw text.
    plugin6, ctx6 = await make_gemini(tmp_path / "net", gemini_config(keys=[key_one, key_two]))
    ctx6.http.responses.extend([RuntimeError(f"socket error {key_one}"), gemini_response("net ok")])
    await deliver(plugin6, ".gem hi", meta)
    assert ctx6.bot.last_text() == "net ok"
    assert len(ctx6.http.requests) == 2
    assert key_one not in ctx6.logger.all_text()
    assert key_one not in all_texts(ctx6)


@pytest.mark.asyncio
async def test_gemini_error_shapes_and_statuses(tmp_path: Path) -> None:
    plugin, ctx = await make_gemini(tmp_path, gemini_config())
    meta = private_meta(20001, 1)

    cases = [
        ("HTTP 401 for https://x: nope", "Gemini ERROR: API key 无效或无权限 (HTTP 401)"),
        ("HTTP 403 for https://x: nope", "Gemini ERROR: API key 无权访问 (HTTP 403)"),
        ("HTTP 404 for https://x: nope", "Gemini ERROR: 模型或接口地址不存在 (HTTP 404)"),
        ("HTTP 429 for https://x: nope", "Gemini ERROR: 请求过于频繁或额度不足 (HTTP 429)"),
        ("HTTP 503 for https://x: nope", "Gemini ERROR: Gemini 服务暂时不可用 (HTTP 503)"),
        ("HTTP 418 for https://x: teapot", "Gemini ERROR: HTTP 418 for https://x: teapot"),
    ]
    for error_text, expected in cases:
        ctx.http.responses.append(HttpRequestError(error_text))
        await deliver(plugin, ".gem hi", meta)
        assert ctx.bot.last_text() == expected

    ctx.http.responses.append({})
    await deliver(plugin, ".gem hi", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: API 响应格式异常(缺少 candidates)"

    ctx.http.responses.append({"promptFeedback": {"blockReason": "SAFETY"}})
    await deliver(plugin, ".gem hi", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: 请求被安全策略拦截 (blockReason: SAFETY)"

    ctx.http.responses.append({"candidates": [{"content": {"parts": []}}]})
    await deliver(plugin, ".gem hi", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: API空返回！"

    ctx.http.responses.append(
        {"candidates": [{"content": {"parts": [{"text": "   "}]}, "finishReason": "MAX_TOKENS"}]}
    )
    await deliver(plugin, ".gem hi", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: API空返回！ (finishReason: MAX_TOKENS)"

    ctx.http.responses.append(
        {"candidates": [{"content": {"role": "model"}, "finishReason": "SAFETY"}]}
    )
    await deliver(plugin, ".gem hi", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: 响应被安全策略拦截 (finishReason: SAFETY)"

    # Thought parts are not shown; visible text parts are concatenated.
    ctx.http.responses.append(
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "internal reasoning", "thought": True},
                            {"text": "vis"},
                            {"text": "ible"},
                        ],
                    },
                    "finishReason": "STOP",
                }
            ]
        }
    )
    await deliver(plugin, ".gem hi", meta)
    assert ctx.bot.last_text() == "visible"
    sid = (20001 << 1) | 1
    snapshot = copy.deepcopy(plugin._histories[sid])
    assert [item["role"] for item in snapshot] == ["user", "model"]
    assert snapshot[-1]["parts"][0]["text"] == "visible"

    ctx.http.responses.append("not json at all")
    await deliver(plugin, ".gem hi", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: API 响应格式异常(不是有效的 JSON)"
    ctx.http.responses.append([])
    await deliver(plugin, ".gem hi", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: API 响应格式异常"
    assert plugin._histories[sid] == snapshot

    ctx.http.responses.append(
        {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "still bad"}}
    )
    await deliver(plugin, ".gem hi", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: still bad"
    assert plugin._histories[sid] == snapshot


@pytest.mark.asyncio
async def test_gemini_black_list_filtering(tmp_path: Path) -> None:
    plugin, ctx = await make_gemini(tmp_path, gemini_config(black_list=["secret", "禁词"]))
    ctx.http.responses.append(gemini_response("reply secret 禁词"))
    await deliver(plugin, ".gem 说 secret 和 禁词", private_meta())
    expected_user = "[User: 20001] 说 __ 和 __\n(QAQ 响应被过滤了)"
    assert ctx.http.requests[0]["json"]["contents"] == [
        {"role": "user", "parts": [{"text": expected_user}]}
    ]
    assert ctx.bot.last_text() == "reply __ __\n(QAQ 响应被过滤了)"
    sid = (20001 << 1) | 1
    assert plugin._histories[sid][0]["parts"][0]["text"] == expected_user
    assert plugin._histories[sid][1]["parts"][0]["text"] == "reply __ __\n(QAQ 响应被过滤了)"
    assert gemini_black_list("a secret b", ["secret"]) == "a __ b\n(QAQ 响应被过滤了)"


@pytest.mark.asyncio
async def test_gemini_history_shrinks_within_limit(tmp_path: Path) -> None:
    plugin, ctx = await make_gemini(
        tmp_path, gemini_config(max_prompt_tokens=2000, max_reply_tokens=500)
    )
    sid = (20001 << 1) | 1
    long_a, long_b = "A" * 600, "B" * 300
    plugin._histories[sid] = [
        {"role": "user", "parts": [{"text": long_a}]},
        {"role": "model", "parts": [{"text": long_b}]},
        {"role": "user", "parts": [{"text": "C" * 300}]},
        {"role": "model", "parts": [{"text": "D" * 300}]},
    ]
    ctx.http.responses.append(gemini_response("shrunk reply"))
    await deliver(plugin, ".gem hi", private_meta())
    payload = ctx.http.requests[0]["json"]["contents"]
    assert estimate_contents_tokens(payload) <= 1500
    assert payload[0]["role"] == "user"
    assert payload[0]["parts"][0]["text"] == "C" * 300
    assert payload[-1]["parts"][0]["text"] == "[User: 20001] hi"
    assert [item["role"] for item in payload] == ["user", "model", "user"]
    assert [item["role"] for item in plugin._histories[sid]] == [
        "user",
        "model",
        "user",
        "model",
    ]
    assert plugin._histories[sid][-1]["parts"][0]["text"] == "shrunk reply"

    # A single oversized message is still sent (newest user message is kept).
    huge = "X" * 3000
    ctx.http.responses.append(gemini_response("huge reply"))
    await deliver(plugin, ".gem " + huge, private_meta())
    payload = ctx.http.requests[-1]["json"]["contents"]
    assert len(payload) == 1
    assert payload[0]["role"] == "user"
    assert payload[0]["parts"][0]["text"] == "[User: 20001] " + huge
    assert len(plugin._histories[sid]) == 2
    assert plugin._histories[sid][1]["parts"][0]["text"] == "huge reply"


@pytest.mark.asyncio
async def test_gemini_vision_path_and_mime(tmp_path: Path) -> None:
    plugin, ctx = await make_gemini(tmp_path, gemini_config())
    meta = private_meta(20001, 3)
    image_url = "http://img.mock/pic.png"
    ctx.http.downloads[image_url] = PNG_BYTES
    ctx.http.responses.append(gemini_response("这是一只猫"))
    await deliver(
        plugin,
        ".gemvi 描述一下 [CQ:image,file=pic.png,url=http://img.mock/pic.png] 谢谢",
        meta,
    )
    assert ctx.bot.last_text() == "这是一只猫"
    assert ctx.http.download_requests == [{"url": image_url, "use_proxy": True}]
    assert list(ctx.download_dir.iterdir()) == []  # temp image cleaned up
    request = ctx.http.requests[0]
    assert request["url"] == (
        "https://gemini.mock.test/v1beta/models/gemini-vision-test:generateContent"
    )
    assert request["json"] == {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": "[User: 20001] 描述一下  谢谢"},
                    {
                        "inline_data": {
                            "mime_type": "image/png",
                            "data": base64.b64encode(PNG_BYTES).decode("ascii"),
                        }
                    },
                ],
            }
        ]
    }
    assert (20001 << 1 | 1) not in plugin._histories  # vision is stateless

    # base64:// images never touch HTTP download.
    encoded_jpeg = base64.b64encode(JPEG_BYTES).decode("ascii")
    ctx.http.responses.append(gemini_response("jpeg ok"))
    await deliver(plugin, f".gemvi [CQ:image,file=base64://{encoded_jpeg}] 看图", meta)
    assert len(ctx.http.download_requests) == 1
    parts = ctx.http.requests[-1]["json"]["contents"][0]["parts"]
    assert parts[0] == {"text": "[User: 20001]  看图"}
    assert parts[1]["inline_data"] == {"mime_type": "image/jpeg", "data": encoded_jpeg}

    # file= as an http URL, file= via OneBot get_image fallback.
    ctx.http.downloads["http://img.mock/direct.webp"] = WEBP_BYTES
    ctx.http.responses.append(gemini_response("webp ok"))
    await deliver(plugin, ".gemvi [CQ:image,file=http://img.mock/direct.webp] 看", meta)
    parts = ctx.http.requests[-1]["json"]["contents"][0]["parts"]
    assert parts[1]["inline_data"]["mime_type"] == "image/webp"
    assert parts[1]["inline_data"]["data"] == base64.b64encode(WEBP_BYTES).decode("ascii")

    ctx.bot.action_handlers["get_image"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"url": "http://img.mock/from-get-image.jpg"},
    }
    ctx.http.downloads["http://img.mock/from-get-image.jpg"] = JPEG_BYTES
    ctx.http.responses.append(gemini_response("get_image ok"))
    await deliver(plugin, ".gemvi 看 [CQ:image,file=abc.image]", meta)
    assert ("get_image", {"file": "abc.image"}) in ctx.bot.calls
    parts = ctx.http.requests[-1]["json"]["contents"][0]["parts"]
    assert parts[1]["inline_data"]["mime_type"] == "image/jpeg"
    assert parts[1]["inline_data"]["data"] == base64.b64encode(JPEG_BYTES).decode("ascii")

    ctx.bot.action_handlers["get_image"] = lambda payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"base64": encoded_jpeg},
    }
    ctx.http.responses.append(gemini_response("get_image b64"))
    await deliver(plugin, ".gemvi 看 [CQ:image,file=def.image]", meta)
    parts = ctx.http.requests[-1]["json"]["contents"][0]["parts"]
    assert parts[1]["inline_data"]["mime_type"] == "image/jpeg"

    # GIF is converted to PNG so Gemini accepts it.
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("P", (2, 2)).save(buffer, format="GIF")
    gif_bytes = buffer.getvalue()
    ctx.http.downloads["http://img.mock/anim.gif"] = gif_bytes
    ctx.http.responses.append(gemini_response("gif ok"))
    await deliver(plugin, ".gemvi 看 [CQ:image,file=anim.gif,url=http://img.mock/anim.gif]", meta)
    parts = ctx.http.requests[-1]["json"]["contents"][0]["parts"]
    assert parts[1]["inline_data"]["mime_type"] == "image/png"
    converted = base64.b64decode(parts[1]["inline_data"]["data"])
    assert converted.startswith(b"\x89PNG\r\n\x1a\n")

    # Text history is untouched by vision requests.
    assert (20001 << 1 | 1) not in plugin._histories
    ctx.http.responses.append(gemini_response("text ok"))
    await deliver(plugin, ".gem hello", meta)
    assert ctx.http.requests[-1]["json"]["contents"] == [
        {"role": "user", "parts": [{"text": "[User: 20001] hello"}]}
    ]


@pytest.mark.asyncio
async def test_gemini_vision_errors_and_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin, ctx = await make_gemini(tmp_path, gemini_config())
    meta = private_meta(20001, 4)

    ctx.http.downloads["http://img.mock/missing.png"] = HttpRequestError(
        "HTTP 404 for http://img.mock/missing.png: not found"
    )
    await deliver(plugin, ".gemvi 看 [CQ:image,file=x,url=http://img.mock/missing.png]", meta)
    assert ctx.bot.last_text().startswith("Gemini ERROR: 图片下载失败:")
    assert ctx.http.requests == []

    ctx.http.downloads["http://img.mock/notimage.bin"] = b"plain text, not an image"
    await deliver(plugin, ".gemvi 看 [CQ:image,file=x,url=http://img.mock/notimage.bin]", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: 不支持的图片格式。"
    assert ctx.http.requests == []

    # get_image that cannot resolve anything -> image fetch error.
    ctx.bot.action_handlers["get_image"] = lambda payload: {"status": "failed", "retcode": 1}
    await deliver(plugin, ".gemvi 看 [CQ:image,file=unknown.image]", meta)
    assert ctx.bot.last_text().startswith("Gemini ERROR: 图片下载失败:")

    # Invalid base64 payload.
    await deliver(plugin, ".gemvi 看 [CQ:image,file=base64://!!!not-base64!!!]", meta)
    assert ctx.bot.last_text().startswith("Gemini ERROR: 图片下载失败:")

    # Oversized image guard.
    ctx.http.downloads["http://img.mock/pic.png"] = PNG_BYTES
    monkeypatch.setattr(gemini_plugin_module, "MAX_IMAGE_BYTES", 8)
    await deliver(plugin, ".gemvi 看 [CQ:image,file=x,url=http://img.mock/pic.png]", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: 图片文件过大。"
    monkeypatch.undo()

    # A successful download followed by an API error returns the API error.
    ctx.http.responses.append({"error": {"code": 400, "message": "vision bad"}})
    await deliver(plugin, ".gemvi 看 [CQ:image,file=x,url=http://img.mock/pic.png]", meta)
    assert ctx.bot.last_text() == "Gemini ERROR: vision bad"

    # Pure helper checks.
    ref = find_first_image("pre [CQ:image,file=a b.png,url=https://x/y.png?q=1&amp;r=2] post")
    assert ref is not None
    assert ref.start == 4
    assert ref.url == "https://x/y.png?q=1&r=2"
    assert ref.file == "a b.png"
    assert find_first_image("no image [CQ:at,qq=1]") is None
    assert sniff_image_mime(PNG_BYTES) == "image/png"
    assert sniff_image_mime(JPEG_BYTES) == "image/jpeg"
    assert sniff_image_mime(WEBP_BYTES) == "image/webp"
    assert sniff_image_mime(b"BM" + b"\x00" * 10) == "image/bmp"
    assert sniff_image_mime(b"GIF89a" + b"\x00" * 10) == "image/gif"
    assert sniff_image_mime(b"xxxxftypheic" + b"\x00" * 4) == "image/heic"
    assert sniff_image_mime(b"garbage", "https://x/y.PNG?x=1") == "image/png"
    assert sniff_image_mime(b"garbage") is None
    assert decode_base64_image("aGVsbG8") == b"hello"
    assert find_first_image("[CQ:image,url=https://x/a.png]").file is None


@pytest.mark.asyncio
async def test_gemini_reload_state_keeps_history(tmp_path: Path) -> None:
    plugin, ctx = await make_gemini(tmp_path, gemini_config())
    sid = (20001 << 1) | 1
    plugin._histories[sid] = [{"role": "user", "parts": [{"text": "keep"}]}]
    updated = gemini_config(
        model="gemini-new", keys=["new-gemini-key"], base_url="https://new.test/v1"
    )
    write_json(ctx.config_dir / "gemini.json", updated, pretty=True)
    assert await plugin.reload_state(None) is True
    assert plugin._settings.model == "gemini-new"
    assert plugin._settings.usable_keys == ["new-gemini-key"]
    assert plugin._settings.base_url == "https://new.test/v1"
    assert plugin._histories[sid] == [{"role": "user", "parts": [{"text": "keep"}]}]
    (ctx.config_dir / "gemini.json").write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError):
        await plugin.reload_state(None)
    assert plugin._settings.model == "gemini-new"


# ======================================================== plugin manager load
@pytest.mark.asyncio
async def test_builtin_packages_load_through_plugin_manager(tmp_path: Path) -> None:
    runtime = BotRuntime(RuntimePaths.at(tmp_path), AppConfig())
    try:
        sources = runtime.manager.refresh_sources()
        assert "openai" in sources and sources["openai"].origin == "builtin"
        assert "gemini" in sources and sources["gemini"].origin == "builtin"
        for name in ("openai", "gemini"):
            result = await runtime.manager.enable(name)
            assert result.ok, result.message
            loaded = runtime.manager.active[name]
            assert loaded.plugin.name == name
            assert isinstance(loaded.plugin, Plugin)
        assert (tmp_path / "config" / "plugins" / "openai" / "openai.json").is_file()
        assert (tmp_path / "config" / "plugins" / "gemini" / "gemini.json").is_file()
        assert "OpenAI GPT-3.5" in await runtime.manager.active["openai"].plugin.help(None)
        assert "gemini: MultiModal AI" in await runtime.manager.active["gemini"].plugin.help(None)
        assert runtime.manager.errors == {}
    finally:
        await runtime.manager.stop_all()
        runtime.log.close()
