"""Targeted tests for the ``responder``, ``randomReply``, ``original``,
``luck``, ``fudu`` and ``hhsh`` default plugins.

All tests use in-process fakes for OneBot and HTTP; no real network access is
performed.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from shinxbot.config import AppConfig
from shinxbot.cq import expand_string_to_message_array
from shinxbot.models import HelpLevel, Message, MsgMeta
from shinxbot.paths import RuntimePaths
from shinxbot.plugin import PluginContext
from shinxbot.runtime import BotRuntime
from shinxbot_plugins import fudu as fudu_mod
from shinxbot_plugins import hhsh as hhsh_mod
from shinxbot_plugins import luck as luck_mod
from shinxbot_plugins import original as original_mod
from shinxbot_plugins import randomReply as random_reply_mod
from shinxbot_plugins import responder as responder_mod

pytestmark = pytest.mark.asyncio

PLUGIN_CLASSES = {
    "responder": responder_mod.PLUGIN,
    "randomReply": random_reply_mod.PLUGIN,
    "original": original_mod.PLUGIN,
    "luck": luck_mod.PLUGIN,
    "fudu": fudu_mod.PLUGIN,
    "hhsh": hhsh_mod.PLUGIN,
}


# --------------------------------------------------------------------- fakes
class ScriptedAPI:
    """In-memory stand-in for ``OneBotAPI`` used by the real ``BotFacade``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.roles: dict[tuple[int, int], str] = {}
        self.members: dict[int, list[int]] = {}
        self.cards: dict[tuple[int, int], str] = {}
        self.nicknames: dict[int, str] = {}
        self.forward_responses: dict[int, Any] = {}
        self.next_message_id = 5000

    async def call(self, action: str, payload: Any = None) -> Any:
        self.calls.append((action, copy.deepcopy(payload)))
        data = payload if isinstance(payload, dict) else {}
        if action == "get_group_member_info":
            uid = int(data.get("user_id", 0))
            gid = int(data.get("group_id", 0))
            role = self.roles.get((gid, uid))
            if role is None:
                return {"status": "failed", "retcode": 1, "data": None}
            return {
                "status": "ok",
                "retcode": 0,
                "data": {
                    "user_id": uid,
                    "group_id": gid,
                    "nickname": self.nicknames.get(uid, f"nick{uid}"),
                    "card": self.cards.get((gid, uid), ""),
                    "role": role,
                },
            }
        if action == "get_group_member_list":
            gid = int(data.get("group_id", 0))
            return {
                "status": "ok",
                "retcode": 0,
                "data": [
                    {
                        "user_id": uid,
                        "group_id": gid,
                        "nickname": self.nicknames.get(uid, f"nick{uid}"),
                    }
                    for uid in self.members.get(gid, [])
                ],
            }
        if action == "get_stranger_info":
            uid = int(data.get("user_id", 0))
            return {
                "status": "ok",
                "retcode": 0,
                "data": {
                    "user_id": uid,
                    "nickname": self.nicknames.get(uid, f"user{uid}"),
                },
            }
        if action == "get_forward_msg":
            mid = int(data.get("message_id", 0))
            return copy.deepcopy(
                self.forward_responses.get(mid, {"status": "failed", "retcode": 1, "data": None})
            )
        if action in {"send_msg", "send_private_msg", "send_group_msg"}:
            self.next_message_id += 1
            return {
                "status": "ok",
                "retcode": 0,
                "data": {"message_id": self.next_message_id},
            }
        return {"status": "ok", "retcode": 0, "data": {}}

    async def get(self, action: str, payload: Any = None) -> Any:
        return await self.call(action, payload)

    def actions(self) -> list[str]:
        return [action for action, _ in self.calls]

    def find(self, action: str) -> list[Any]:
        return [payload for name, payload in self.calls if name == action]

    def sent(self) -> list[dict[str, Any]]:
        return [payload for action, payload in self.calls if action == "send_msg"]

    def sent_texts(self) -> list[str]:
        return [str(payload.get("message")) for payload in self.sent()]

    def clear(self) -> None:
        self.calls.clear()


class FakeHttp:
    """Records external HTTP usage; never opens a socket."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.gets: list[str] = []
        self.downloads: list[tuple[str, Path]] = []
        self.post_handler: Any = None
        self.download_handler: Any = None

    async def post(self, url: str, *, json: Any = None, **kwargs: Any) -> Any:
        self.posts.append({"url": url, "json": copy.deepcopy(json)})
        if self.post_handler is not None:
            result = self.post_handler(url, json)
            if isinstance(result, BaseException):
                raise result
            return result
        return "[]"

    async def get(self, url: str, **kwargs: Any) -> str:
        self.gets.append(url)
        return ""

    async def download(self, url: str, destination: Any, **kwargs: Any) -> Path:
        target = Path(destination)
        self.downloads.append((url, target))
        if self.download_handler is not None:
            result = self.download_handler(url, target)
            if isinstance(result, BaseException):
                raise result
            if result is not None:
                return Path(result)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"downloaded:" + url.encode("utf-8"))
        return target


class FixedRng:
    def __init__(self, value: int) -> None:
        self.value = value
        self.calls: list[int] = []

    def randrange(self, limit: int) -> int:
        self.calls.append(limit)
        assert limit == 100
        return self.value


class PluginEnv:
    def __init__(self, root: Path, name: str) -> None:
        self.root = root
        self.name = name
        config = AppConfig()
        config.admin.operators = [10001]
        config.onebot.listen_host = "127.0.0.1"
        config.onebot.listen_port = 0
        config.recovery.enabled = False
        self.runtime = BotRuntime(RuntimePaths.at(root), config)
        self.runtime.bot_qq = 10000
        self.api = ScriptedAPI()
        self.runtime.api.call = self.api.call  # type: ignore[method-assign]
        self.runtime.api.get = self.api.get  # type: ignore[method-assign]
        self.http = FakeHttp()
        self.runtime.http = self.http  # type: ignore[assignment]
        cls = PLUGIN_CLASSES[name]
        asset_name = getattr(cls, "resource_name", None) or name
        self.ctx = PluginContext(self.runtime, name, asset_name=asset_name, staged=True)
        self.plugin = cls(self.ctx)
        self.message: Message | None = None

    async def setup(self) -> None:
        await self.plugin.setup()
        self.ctx._activate()

    @property
    def config_path(self) -> Path:
        return self.root / "config" / "plugins" / self.name


async def make_env(root: Path, name: str) -> PluginEnv:
    env = PluginEnv(root, name)
    await env.setup()
    return env


def make_message(
    text: str,
    *,
    message_type: str = "group",
    uid: int = 20002,
    gid: int = 30001,
    mid: int = 100,
) -> Message:
    if message_type == "private":
        group_id = 0
    else:
        group_id = gid
    meta = MsgMeta(message_type, uid, group_id, mid)
    return Message(
        text=text,
        meta=meta,
        segments=expand_string_to_message_array(text),
        raw={},
        raw_message=text,
    )


async def send_to(
    plugin: Any,
    text: str,
    *,
    message_type: str = "group",
    uid: int = 20002,
    gid: int = 30001,
    mid: int = 100,
) -> Message:
    message = make_message(text, message_type=message_type, uid=uid, gid=gid, mid=mid)
    await plugin.on_message(message, message.meta)
    return message


def last_sent(api: ScriptedAPI) -> str:
    messages = api.sent()
    assert messages, "no send_msg call was made"
    return str(messages[-1]["message"])


def read_config(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def group_event(text: str, *, uid: int = 20002, gid: int = 30001, mid: int = 900) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": gid,
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


# ================================================================== responder
async def test_responder_group_commands_permissions_and_storage(tmp_path: Path):
    env = await make_env(tmp_path, "responder")
    api, plugin = env.api, env.plugin
    config_path = env.config_path / "responder.json"
    gid, admin, member = 30001, 20001, 20002
    api.roles[(gid, admin)] = "admin"
    api.roles[(gid, member)] = "member"
    api.nicknames[member] = "MemberNick"
    api.cards[(gid, member)] = "群名片"

    # Setup creates the config file with an empty object.
    assert read_config(config_path) == {}
    # Backup includes resource/reply under resource/reply/.
    entries = env.runtime.backup.snapshot().get("responder", [])
    assert any(
        Path(entry.path).resolve() == (tmp_path / "resource" / "reply").resolve()
        and entry.rele_path == PurePosixPath("resource/reply")
        for entry in entries
    )

    # Non-administrator add is silently ignored.
    await send_to(plugin, "reply.add hello hi there", uid=member)
    assert api.sent() == []
    assert read_config(config_path) == {}

    # Group administrator can add; response is stored under the group id.
    await send_to(plugin, "reply.add hello 你好 {{username}}", uid=admin)
    assert last_sent(api) == "添加成功"
    assert read_config(config_path) == {"30001": {"hello": "你好 {{username}}"}}

    # Trigger uses the sender's group card name.
    api.clear()
    await send_to(plugin, "hello", uid=member)
    sent = api.sent()[-1]
    assert sent["message"] == "你好 群名片"
    assert sent["message_type"] == "group"
    assert sent["group_id"] == gid
    assert sent["user_id"] == member

    # Listing requires group admin/op; plain members get nothing.
    api.clear()
    await send_to(plugin, "reply.list", uid=member)
    assert api.sent() == []
    await send_to(plugin, "reply.list", uid=admin)
    assert last_sent(api) == "hello"

    # Non-admin delete is silent and leaves state untouched.
    api.clear()
    await send_to(plugin, "reply.del hello", uid=member)
    assert api.sent() == []
    assert "hello" in read_config(config_path)["30001"]

    api.clear()
    await send_to(plugin, "reply.del hello", uid=admin)
    assert last_sent(api) == "删除成功"
    assert read_config(config_path)["30001"] == {}

    api.clear()
    await send_to(plugin, "reply.del hello", uid=admin)
    assert last_sent(api) == "没有找到对应的触发消息"

    api.clear()
    await send_to(plugin, "hello", uid=member)
    assert api.sent() == []


async def test_responder_private_commands_and_pending_second_message(tmp_path: Path):
    env = await make_env(tmp_path, "responder")
    api, plugin = env.api, env.plugin
    config_path = env.config_path / "responder.json"
    gid, other_gid, op, member = 30001, 30002, 10001, 20002

    # Private operator command with explicit group id.
    await send_to(plugin, "reply.add 30001 greet hello there", message_type="private", uid=op)
    assert last_sent(api) == "添加成功"
    assert read_config(config_path)["30001"]["greet"] == "hello there"

    # Permission check uses the target group's role, even in private chat.
    api.roles[(gid, member)] = "admin"
    api.clear()
    await send_to(plugin, "reply.add 30001 adminadd yes", message_type="private", uid=member)
    assert last_sent(api) == "添加成功"

    # A private non-operator who is not an admin of the target group is ignored.
    api.clear()
    await send_to(plugin, "reply.add 30001 denied no", message_type="private", uid=20003)
    assert api.sent() == []
    assert "denied" not in read_config(config_path)["30001"]

    # Malformed explicit group id.
    await send_to(plugin, "reply.add notanumber x y", message_type="private", uid=op)
    assert last_sent(api) == responder_mod.ADD_PRIVATE_ERROR

    # Pending second-message add in a group, with an image reply.
    api.clear()
    api.roles[(gid, op)] = "admin"
    await send_to(plugin, "reply.add ping", uid=op, mid=310)
    assert last_sent(api) == responder_mod.SEND_MESSAGE_PROMPT
    api.clear()
    await send_to(
        plugin,
        "pong [CQ:image,file=pic.png,url=https://example.test/pic.png]",
        uid=op,
        mid=311,
    )
    assert last_sent(api) == "添加成功"
    pic = (tmp_path / "resource" / "reply" / "pic.png").resolve()
    assert env.http.downloads == [("https://example.test/pic.png", pic)]
    assert pic.is_file()
    stored = read_config(config_path)["30001"]["ping"]
    assert stored == f"pong [CQ:image,file=file://{pic},id=40000]"

    # Pending add in private chat; the second message may contain newlines.
    api.clear()
    await send_to(plugin, "reply.add 30001 multi", message_type="private", uid=op)
    assert last_sent(api) == responder_mod.SEND_MESSAGE_PROMPT
    await send_to(plugin, "line one\nline two", message_type="private", uid=op, mid=312)
    assert last_sent(api) == "添加成功"
    assert read_config(config_path)["30001"]["multi"] == "line one\nline two"

    # Stored private-add reply is usable from the group by anyone by default.
    api.clear()
    role_after = api.roles.pop((gid, member), None)
    await send_to(plugin, "multi", uid=member)
    assert last_sent(api) == "line one\nline two"
    if role_after is not None:
        api.roles[(gid, member)] = role_after

    # Pending state is scoped per chat: a command in another group is not
    # swallowed as the pending response of the first group.
    api.clear()
    api.roles[(other_gid, op)] = "admin"
    await send_to(plugin, "reply.add solo", uid=op, gid=gid, mid=320)
    assert last_sent(api) == responder_mod.SEND_MESSAGE_PROMPT
    api.clear()
    await send_to(plugin, "reply.add other works", uid=op, gid=other_gid, mid=321)
    assert last_sent(api) == "添加成功"
    cfg = read_config(config_path)
    assert "other" in cfg[str(other_gid)]
    assert "solo" not in cfg[str(gid)]
    # The original group's pending add is still waiting for its second message.
    api.clear()
    await send_to(plugin, "reply for solo", uid=op, gid=gid, mid=322)
    assert last_sent(api) == "添加成功"
    assert read_config(config_path)[str(gid)]["solo"] == "reply for solo"

    # Pending entries expire instead of swallowing later messages.
    await send_to(plugin, "reply.add expire", uid=op, gid=gid, mid=330)
    assert last_sent(api) == responder_mod.SEND_MESSAGE_PROMPT
    for key in list(plugin._pending):
        plugin._pending[key].expires_at = 0.0
    api.clear()
    await send_to(plugin, "reply.add later works", uid=op, gid=gid, mid=331)
    assert last_sent(api) == "添加成功"
    cfg = read_config(config_path)
    assert "expire" not in cfg[str(gid)]
    assert cfg[str(gid)]["later"] == "works"


async def test_responder_private_routing_list_and_trigger_by(tmp_path: Path):
    env = await make_env(tmp_path, "responder")
    api, plugin = env.api, env.plugin
    config_path = env.config_path / "responder.json"
    gid, op, admin, member = 30001, 10001, 20001, 20002
    api.roles[(gid, admin)] = "admin"
    api.roles[(gid, member)] = "member"
    api.roles[(gid, op)] = "member"
    api.nicknames[member] = "小明"
    api.nicknames[op] = "BotOp"

    config_path.write_text(
        json.dumps(
            {
                "30001": {"hello": "hi {{username}}", "only": "secret"},
                "30002": {"hello": "other group"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert await plugin.reload_state(None) is True

    # Private lookup: "<trigger> <group_id>" reads a group trigger and answers
    # in the private chat, substituting the target group's display name.
    api.clear()
    await send_to(plugin, "hello 30001", message_type="private", uid=member, mid=50)
    sent = api.sent()
    assert len(sent) == 1
    assert sent[0]["message"] == "hi 小明"
    assert sent[0]["message_type"] == "private"
    assert sent[0]["user_id"] == member
    assert "group_id" not in sent[0]

    # Private messages without a space or with an invalid group id are ignored.
    api.clear()
    await send_to(plugin, "hello", message_type="private", uid=member)
    await send_to(plugin, "hello abc", message_type="private", uid=member)
    assert api.sent() == []

    # C++ my_string2uint64 parses the first numeric run.
    api.clear()
    await send_to(plugin, "hello 30001junk", message_type="private", uid=member)
    assert api.sent()[0]["message"] == "hi 小明"

    # Normal group trigger.
    api.clear()
    await send_to(plugin, "hello", uid=member)
    assert last_sent(api) == "hi 小明"

    # Restrict triggers to admins.
    api.clear()
    await send_to(plugin, "reply.trigger 1", uid=admin)
    assert last_sent(api) == "触发人设置为管理"
    assert read_config(config_path)["trigger_by"] == {"30001": 1}

    api.clear()
    await send_to(plugin, "hello", uid=member)
    assert api.sent() == []
    await send_to(plugin, "hello", uid=admin)
    assert last_sent(api) == "hi nick20001"
    # Bot operators bypass the group-admin restriction even with member role.
    api.clear()
    await send_to(plugin, "hello", uid=op)
    assert last_sent(api) == "hi BotOp"

    # Unauthorized trigger changes get the specific error; add/del are silent.
    api.clear()
    await send_to(plugin, "reply.trigger 0", uid=member)
    assert last_sent(api) == "只有群管理员可以设置触发人"
    api.clear()
    await send_to(plugin, "reply.add t v", uid=member)
    await send_to(plugin, "reply.del only", uid=member)
    assert api.sent() == []

    # Invalid trigger arguments.
    api.clear()
    await send_to(plugin, "reply.trigger x", uid=admin)
    assert last_sent(api) == "参数错误。0: 全员；1：管理"
    await send_to(plugin, "reply.trigger", uid=admin)
    assert api.sent()[-1]["message"] == "参数错误。0: 全员；1：管理"

    # Back to everyone.
    api.clear()
    await send_to(plugin, "reply.trigger 0", uid=admin)
    assert last_sent(api) == "触发人设置为全员"
    assert read_config(config_path)["trigger_by"] == {"30001": 0}
    api.clear()
    await send_to(plugin, "hello", uid=member)
    assert last_sent(api) == "hi 小明"

    # Private trigger command with a group id.
    api.clear()
    await send_to(plugin, "reply.trigger 30001 1", message_type="private", uid=admin)
    assert last_sent(api) == "触发人设置为管理"
    assert read_config(config_path)["trigger_by"] == {"30001": 1}

    # Non-admin in private gets the permission wording, not silence.
    api.clear()
    await send_to(plugin, "reply.trigger 30001 0", message_type="private", uid=20003)
    assert last_sent(api) == "只有群管理员可以设置触发人"

    # Private list: valid group lists triggers sorted, invalid/missing id errors.
    api.clear()
    await send_to(plugin, "reply.list", message_type="private", uid=op)
    assert last_sent(api) == responder_mod.LIST_PRIVATE_ERROR
    api.clear()
    await send_to(plugin, "reply.list 30001", message_type="private", uid=op)
    assert last_sent(api) == "hello\nonly"
    # Non-admin private list is silently ignored.
    api.clear()
    await send_to(plugin, "reply.list 30001", message_type="private", uid=member)
    assert api.sent() == []

    # Private parse errors for add/del/trigger.
    api.clear()
    await send_to(plugin, "reply.del 30001", message_type="private", uid=op)
    assert last_sent(api) == responder_mod.ADD_PRIVATE_ERROR
    api.clear()
    await send_to(plugin, "reply.trigger 30001", message_type="private", uid=op)
    assert last_sent(api) == responder_mod.TRIGGER_PRIVATE_ERROR


async def test_responder_help_reload_forward_and_username(tmp_path: Path):
    env = await make_env(tmp_path, "responder")
    api, plugin = env.api, env.plugin
    config_path = env.config_path / "responder.json"
    gid, op = 30001, 10001
    reply_dir = (tmp_path / "resource" / "reply").resolve()

    # Help output uses real newlines and keeps the reference wording.
    await send_to(plugin, "reply.help", uid=20002)
    help_text = last_sent(api)
    assert help_text == responder_mod.HELP_TEXT
    assert "\\n" not in help_text
    lines = help_text.splitlines()
    assert lines[0] == "固定消息回复功能。"
    assert lines[-1] == "只能由群管理员操作。"
    assert any("{{username}}" in line for line in lines)
    assert await plugin.help(None) == responder_mod.HELP_SHORT

    # Forwarded message localization and "[fwd]" serialization.
    api.forward_responses[777] = {
        "status": "ok",
        "retcode": 0,
        "data": {
            "messages": [
                {
                    "user_id": 555,
                    "sender": {"nickname": "Alice"},
                    "time": 1700000000,
                    "message": [
                        {"type": "text", "data": {"text": "hello "}},
                        {
                            "type": "image",
                            "data": {
                                "file": "fw.png",
                                "url": "https://example.test/fw.png?a=1&amp;b=2",
                            },
                        },
                    ],
                },
                {
                    "user_id": 556,
                    "sender": {"nickname": "Bob"},
                    "time": 1700000001,
                    "message": "plain &amp; text",
                },
            ],
            "message_format": "array",
        },
    }
    api.clear()
    await send_to(plugin, "reply.add fwd", uid=op, mid=700)
    assert last_sent(api) == responder_mod.SEND_MESSAGE_PROMPT
    api.clear()
    message = await send_to(plugin, "[CQ:forward,id=ignored]", uid=op, mid=777)
    assert message.message_id == 777
    assert api.actions()[0] == "get_forward_msg"
    assert api.find("get_forward_msg") == [{"message_id": 777}]
    assert env.http.downloads == [("https://example.test/fw.png?a=1&b=2", reply_dir / "fw.png")]
    assert last_sent(api) == "添加成功"

    stored = read_config(config_path)["30001"]["fwd"]
    assert stored.startswith("[fwd]")
    payload = json.loads(stored[5:])
    assert payload["message_format"] == "array"
    nodes = payload["messages"]
    assert len(nodes) == 2
    assert nodes[0]["type"] == "node"
    assert nodes[0]["data"]["user_id"] == 555
    assert nodes[0]["data"]["nickname"] == "Alice"
    assert nodes[0]["data"]["time"] == 1700000000
    local_fw = reply_dir / "fw.png"
    assert nodes[0]["data"]["content"] == f"hello [CQ:image,file=file://{local_fw},id=40000]"
    # Plain string message content is left untouched.
    assert nodes[1]["data"]["content"] == "plain &amp; text"
    assert nodes[1]["data"]["nickname"] == "Bob"
    # jsoncpp-style output is pretty printed.
    assert "\n" in stored[5:]
    assert '"message_format" : "array"' in stored

    # Trigger in a group sends the stored messages through the forward API.
    api.clear()
    await send_to(plugin, "fwd", uid=20002, mid=808)
    group_calls = api.find("send_group_forward_msg")
    assert len(group_calls) == 1
    assert group_calls[0]["group_id"] == gid
    assert group_calls[0]["message"] == nodes
    assert api.find("send_msg") == []

    # Triggering the same group reply from private uses send_private_forward_msg.
    api.clear()
    await send_to(plugin, "fwd 30001", message_type="private", uid=20002)
    private_calls = api.find("send_private_forward_msg")
    assert len(private_calls) == 1
    assert private_calls[0]["user_id"] == 20002
    assert private_calls[0]["message"] == nodes
    assert api.find("send_group_forward_msg") == []

    # Failed get_forward_msg sends the error, stores "" and still reports success.
    api.forward_responses[778] = {
        "status": "failed",
        "retcode": 1,
        "data": None,
        "wording": "bad",
    }
    api.clear()
    await send_to(plugin, "reply.add badfwd", uid=op, mid=701)
    assert last_sent(api) == responder_mod.SEND_MESSAGE_PROMPT
    api.clear()
    await send_to(plugin, "[CQ:forward,id=x]", uid=op, mid=778)
    assert api.sent_texts() == ["获取转发消息失败", "添加成功"]
    assert read_config(config_path)["30001"]["badfwd"] == ""
    api.clear()
    await send_to(plugin, "badfwd", uid=20002)
    assert api.sent() == []

    # {{username}} is substituted before forward detection and for normal text.
    config_path.write_text(
        json.dumps(
            {"30001": {"who": "user={{username}}", "missing": "[fwd]not json"}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert await plugin.reload_state(None) is True
    api.clear()
    await send_to(plugin, "who", uid=20002)
    assert last_sent(api) == "user=user20002"
    # A malformed stored forward payload is ignored without crashing.
    api.clear()
    await send_to(plugin, "missing", uid=20002)
    assert api.calls == []


async def test_responder_image_localization_is_sandboxed(tmp_path: Path):
    env = await make_env(tmp_path, "responder")
    api, http, plugin = env.api, env.http, env.plugin
    config_path = env.config_path / "responder.json"
    reply_dir = (tmp_path / "resource" / "reply").resolve()

    def handler(url: str, destination: Path) -> Any:
        if "fail" in url:
            return RuntimeError("download failed")
        return None

    http.download_handler = handler

    segments = (
        "[CQ:image,file=../../escape.png,url=https://example.test/a.png]"
        "[CQ:image,file=..\\..\\win_escape.png,url=https://example.test/b.png]"
        "[CQ:image,file=C:\\Windows\\win.ini,url=https://example.test/c.png]"
        "[CQ:image,file=/abs/path/abs.png,url=https://example.test/d.png]"
        "[CQ:image,file=badurl.png,url=file:///etc/passwd]"
        "[CQ:image,file=failing.png,url=https://example.test/fail.png]"
        "[CQ:image,file=CON.png,url=https://example.test/e.png]"
        "[CQ:image,file=no_url.png]"
    )
    await send_to(plugin, f"reply.add img {segments}", uid=10001)
    assert last_sent(api) == "添加成功"

    urls = [url for url, _ in http.downloads]
    assert urls == [
        "https://example.test/a.png",
        "https://example.test/b.png",
        "https://example.test/c.png",
        "https://example.test/d.png",
        "https://example.test/fail.png",
        "https://example.test/e.png",
    ]
    destinations = [dest.resolve() for _, dest in http.downloads]
    assert all(dest.parent == reply_dir for dest in destinations)
    assert [dest.name for dest in destinations] == [
        "escape.png",
        "win_escape.png",
        "win.ini",
        "abs.png",
        "failing.png",
        "_CON.png",
    ]
    for dest in destinations:
        if dest.name != "failing.png":
            assert dest.is_file()
    assert not (reply_dir / "failing.png").exists()
    # Nothing escaped the reply directory.
    assert not (tmp_path / "escape.png").exists()
    assert not (tmp_path / "resource" / "escape.png").exists()
    assert not (tmp_path / "win_escape.png").exists()
    assert not (tmp_path / "resource" / "win_escape.png").exists()
    assert not (tmp_path / "resource" / "reply" / ".." / "escape.png").exists()

    stored = read_config(config_path)["30001"]["img"]
    for name in ["escape.png", "win_escape.png", "win.ini", "abs.png", "_CON.png"]:
        assert f"[CQ:image,file=file://{reply_dir / name},id=40000]" in stored
    assert "[CQ:image,file=badurl.png,url=file:///etc/passwd]" in stored
    assert "[CQ:image,file=failing.png,url=https://example.test/fail.png]" in stored
    assert "[CQ:image,file=no_url.png]" in stored

    # Forwarded image segments use the same filename sandbox.
    api.forward_responses[900] = {
        "status": "ok",
        "retcode": 0,
        "data": {
            "messages": [
                {
                    "user_id": 1,
                    "sender": {"nickname": "N"},
                    "time": 1,
                    "message": [
                        {
                            "type": "image",
                            "data": {
                                "file": "../../fw_escape.png",
                                "url": "https://example.test/fw.png",
                            },
                        },
                        {
                            "type": "image",
                            "data": {
                                "file": "fw_fail.png",
                                "url": "https://example.test/fail_fw.png",
                            },
                        },
                    ],
                }
            ]
        },
    }
    api.clear()
    await send_to(plugin, "reply.add fwimg", uid=10001, mid=800)
    assert last_sent(api) == responder_mod.SEND_MESSAGE_PROMPT
    api.clear()
    await send_to(plugin, "[CQ:forward,id=x]", uid=10001, mid=900)
    assert last_sent(api) == "添加成功"
    fw_target = reply_dir / "fw_escape.png"
    assert fw_target.is_file()
    assert not (tmp_path / "fw_escape.png").exists()
    payload = json.loads(read_config(config_path)["30001"]["fwimg"][5:])
    content = payload["messages"][0]["data"]["content"]
    assert content == (
        f"[CQ:image,file=file://{fw_target},id=40000]"
        "[CQ:image,file=fw_fail.png,url=https://example.test/fail_fw.png]"
    )
    assert not (reply_dir / "fw_fail.png").exists()


# ================================================================= randomReply
async def test_random_reply_management_permissions_and_list_views(tmp_path: Path):
    env = await make_env(tmp_path, "randomReply")
    api, plugin = env.api, env.plugin
    config_path = env.config_path / "randomReply.json"
    gid, admin, member, op = 30001, 20001, 20002, 10001
    api.roles[(gid, admin)] = "admin"
    api.roles[(gid, member)] = "member"

    assert read_config(config_path) == []
    api.roles[(gid, op)] = "member"

    # Plain group member cannot add; silent.
    await send_to(plugin, "rp.add 555 100 hello", uid=member)
    assert api.sent() == []
    assert read_config(config_path) == []

    # Group admin can add.
    await send_to(plugin, "rp.add 555 100 hello", uid=admin)
    assert last_sent(api) == "Reply added successfully."
    assert read_config(config_path) == [{"userid": 555, "poss": 100, "msg": "hello"}]

    # Private operator can add; percentage suffix parsed like C++.
    api.clear()
    await send_to(
        plugin,
        "rp.add 556 50% hello world  ",
        message_type="private",
        uid=op,
    )
    assert last_sent(api) == "Reply added successfully."
    assert {"userid": 556, "poss": 50, "msg": "hello world"} in read_config(config_path)

    # Overwrite existing entry; my_string2uint64 accepts non-numeric possibility as 0.
    api.clear()
    await send_to(plugin, "rp.add 555 0 changed", uid=admin)
    assert last_sent(api) == "Reply added successfully."
    await send_to(plugin, "rp.add 559 abc stored", uid=admin)
    assert last_sent(api) == "Reply added successfully."
    entries = read_config(config_path)
    assert {"userid": 555, "poss": 0, "msg": "changed"} in entries
    assert {"userid": 559, "poss": 0, "msg": "stored"} in entries

    # Validation errors leave the configuration untouched.
    before = config_path.read_text(encoding="utf-8")
    cases = [
        ("rp.add", random_reply_mod.ADD_FORMAT_ERROR),
        ("rp.add 0 100 hi", random_reply_mod.ADD_FORMAT_ERROR),
        ("rp.add 123 50", random_reply_mod.ADD_FORMAT_ERROR),
        ("rp.add 123 101 hi", random_reply_mod.POSSIBILITY_ERROR),
        ("rp.add 123 150% hi", random_reply_mod.POSSIBILITY_ERROR),
        ("rp.add abc 50 hi", random_reply_mod.ADD_FORMAT_ERROR),
        ("rp.del 0", random_reply_mod.DEL_FORMAT_ERROR),
        ("rp.del notanumber", random_reply_mod.DEL_FORMAT_ERROR),
    ]
    for text, expected in cases:
        api.clear()
        await send_to(plugin, text, uid=admin)
        assert last_sent(api) == expected, text
    assert config_path.read_text(encoding="utf-8") == before

    # Private non-operator management is silent.
    api.clear()
    await send_to(plugin, "rp.add 777 100 x", message_type="private", uid=member)
    await send_to(plugin, "rp.del 556", message_type="private", uid=member)
    assert api.sent() == []

    # Delete removes even absent ids "successfully"; extra args are ignored.
    api.clear()
    await send_to(plugin, "rp.del 556 extra", uid=admin)
    assert last_sent(api) == "Reply removed successfully."
    api.clear()
    await send_to(plugin, "rp.del 999", uid=admin)
    assert last_sent(api) == "Reply removed successfully."

    # Configure three entries directly (including one non-member) and reload.
    config_path.write_text(
        json.dumps(
            [
                {"userid": 556, "poss": 50, "msg": "hello world"},
                {"userid": 777, "poss": 100, "msg": "seven"},
                {"userid": 888, "poss": 10, "msg": "outside"},
            ]
        ),
        encoding="utf-8",
    )
    assert await plugin.reload_state(None) is True
    api.members[gid] = [556, 777, 20002]

    # Any group member may list; only configured users in this group appear.
    api.clear()
    await send_to(plugin, "rp.list", uid=member)
    assert last_sent(api) == (
        "Replies for users in this group:\n"
        "User ID: 556 | Probability: 50% | Message: hello world\n"
        "User ID: 777 | Probability: 100% | Message: seven"
    )
    listing = last_sent(api)
    assert "888" not in listing
    assert "\\n" not in listing

    # Empty filtered group listing sends nothing at all.
    api.members[gid] = [20002]
    api.clear()
    await send_to(plugin, "rp.list extra args", uid=member)
    assert api.sent() == []

    # Private non-operator is denied explicitly.
    api.clear()
    await send_to(plugin, "rp.list", message_type="private", uid=member)
    assert last_sent(api) == "You do not have permission to view this list."

    # Private operator sees every entry in ascending user id order.
    api.clear()
    await send_to(plugin, "rp.list", message_type="private", uid=op)
    assert last_sent(api) == (
        "All configured replies:\n"
        "User ID: 556 | Probability: 50% | Message: hello world\n"
        "User ID: 777 | Probability: 100% | Message: seven\n"
        "User ID: 888 | Probability: 10% | Message: outside"
    )

    # Empty private list from an operator sends only the header.
    config_path.write_text("[]", encoding="utf-8")
    assert await plugin.reload_state(None) is True
    api.clear()
    await send_to(plugin, "rp.list", message_type="private", uid=op)
    assert last_sent(api) == "All configured replies:"


async def test_random_reply_auto_reply_probability_and_help(tmp_path: Path):
    env = await make_env(tmp_path, "randomReply")
    api, plugin = env.api, env.plugin
    config_path = env.config_path / "randomReply.json"
    config_path.write_text(
        json.dumps(
            [
                {"userid": 555, "poss": 100, "msg": "always"},
                {"userid": 557, "poss": 0, "msg": "never"},
                {"userid": 558, "poss": 50, "msg": "half"},
            ]
        ),
        encoding="utf-8",
    )
    assert await plugin.reload_state(None) is True

    # Unconfigured users are ignored even for arbitrary messages.
    await send_to(plugin, "hello", uid=424242)
    assert api.sent() == []

    # 100% in group and private.
    await send_to(plugin, "hello", uid=555)
    assert last_sent(api) == "always"
    await send_to(plugin, "hello", message_type="private", uid=555)
    assert last_sent(api) == "always"

    # 0% never replies.
    api.clear()
    await send_to(plugin, "hi", uid=557)
    assert api.sent() == []

    # 50% boundary: roll < possibility replies, roll >= possibility does not.
    plugin._rng = FixedRng(49)
    api.clear()
    await send_to(plugin, "hi", uid=558)
    assert last_sent(api) == "half"
    assert plugin._rng.calls == [100]
    plugin._rng = FixedRng(50)
    api.clear()
    await send_to(plugin, "hi", uid=558)
    assert api.sent() == []

    # A configured non-manager sending rp.add is swallowed by the command
    # handler (no auto reply), exactly like the reference.
    plugin._rng = FixedRng(0)
    api.clear()
    await send_to(plugin, "rp.add 1 100 x", uid=555)
    assert api.sent() == []

    # An unhandled "rp." token from a configured user falls through to auto reply.
    api.clear()
    await send_to(plugin, "rp.unknown", uid=555)
    assert last_sent(api) == "always"

    # Handled rp.list from a configured user does not also auto reply.
    api.clear()
    await send_to(plugin, "rp.list", uid=555)
    assert api.sent() == []

    # Stored reply whitespace is trimmed by the bot facade on send.
    config_path.write_text(
        json.dumps([{"userid": 555, "poss": 100, "msg": "  spaced  "}]),
        encoding="utf-8",
    )
    assert await plugin.reload_state(None) is True
    plugin._rng = FixedRng(0)
    api.clear()
    await send_to(plugin, "anything", uid=555)
    assert last_sent(api) == "spaced"

    # Help variants: extended text only for a verified group admin.
    gid, admin, member = 30001, 20001, 20002
    api.roles[(gid, admin)] = "admin"
    api.roles[(gid, member)] = "member"
    meta_admin = MsgMeta("group", admin, gid, 1)
    meta_member = MsgMeta("group", member, gid, 1)
    meta_private_op = MsgMeta("private", 10001, 0, 1)
    assert await plugin.help(meta_member, HelpLevel.GROUP_ADMIN) == random_reply_mod.PUBLIC_HELP
    assert await plugin.help(meta_admin, HelpLevel.GROUP_ADMIN) == random_reply_mod.GROUP_ADMIN_HELP
    assert await plugin.help(meta_admin, HelpLevel.BOT_ADMIN) == random_reply_mod.PUBLIC_HELP
    assert await plugin.help(meta_private_op, HelpLevel.BOT_ADMIN) == random_reply_mod.PUBLIC_HELP
    assert "\\n" not in random_reply_mod.PUBLIC_HELP
    assert len(random_reply_mod.GROUP_ADMIN_HELP.splitlines()) == 5
    assert "rp.add <userid> <possibility in %> <message>" in (random_reply_mod.GROUP_ADMIN_HELP)


async def test_random_reply_config_loading_and_token_quirks(tmp_path: Path):
    env = await make_env(tmp_path, "randomReply")
    api, plugin = env.api, env.plugin
    config_path = env.config_path / "randomReply.json"

    # Duplicate ids keep the first entry (std::map::emplace); malformed rows
    # are skipped rather than crashing the plugin.
    config_path.write_text(
        json.dumps(
            [
                {"userid": 556, "poss": 100, "msg": "first"},
                {"userid": 556, "poss": 0, "msg": "second"},
                {"userid": "bad", "poss": 100, "msg": "skip"},
                {"poss": 100, "msg": "missing uid"},
                "not-an-object",
                {"userid": 777, "poss": 100, "msg": "ok"},
                {"userid": 778, "poss": 0, "msg": "zero"},
            ]
        ),
        encoding="utf-8",
    )
    assert await plugin.reload_state(None) is True
    assert plugin._replies[556] == (100, "first")
    assert plugin._replies[777] == (100, "ok")
    assert 778 in plugin._replies

    plugin._rng = FixedRng(0)
    api.clear()
    await send_to(plugin, "hi", uid=556)
    assert last_sent(api) == "first"

    # The raw check is not trimmed: a leading-space command from an
    # unconfigured user is ignored, but works for a configured user.
    api.clear()
    await send_to(plugin, "  rp.add 600 100 ws", uid=10001)
    assert api.sent() == []
    api.roles[(30001, 556)] = "admin"
    api.clear()
    await send_to(plugin, "  rp.add 600 100 ws", uid=556)
    assert last_sent(api) == "Reply added successfully."
    assert any(entry["userid"] == 600 for entry in read_config(config_path))

    # Invalid JSON reloads to an empty table and reports success (C++ reload).
    config_path.write_text("{not json", encoding="utf-8")
    assert await plugin.reload_state(None) is True
    assert plugin._replies == {}
    api.clear()
    await send_to(plugin, "hi", uid=556)
    assert api.sent() == []

    # Invalid config on startup does not abort setup.
    env2 = PluginEnv(tmp_path / "second", "randomReply")
    (env2.config_path).mkdir(parents=True, exist_ok=True)
    (env2.config_path / "randomReply.json").write_text("{broken", encoding="utf-8")
    await env2.setup()
    assert env2.plugin._replies == {}


# =================================================================== original
async def test_original_two_step_flow_help_and_escape(tmp_path: Path):
    env = await make_env(tmp_path, "original")
    api, plugin = env.api, env.plugin
    uid = 20002

    # Unrelated messages do not even mark as read.
    await send_to(plugin, "hello", uid=uid, mid=10)
    assert api.calls == []

    # Step one.
    await send_to(plugin, ".original", uid=uid, mid=11)
    assert api.calls[0] == ("mark_msg_as_read", {"message_id": 11})
    assert last_sent(api) == "Please send your message."
    assert len(plugin._pending) == 1

    # Another user's message neither completes nor clears the pending state.
    api.clear()
    await send_to(plugin, "hello", uid=20003, mid=12)
    assert api.calls == []

    # .original.help while pending is still help: real newline wording, no
    # mark-read and pending remains armed. Leading whitespace is trimmed for
    # the exact help match because the pending check admits the message.
    api.clear()
    await send_to(plugin, " .original.help ", uid=uid, mid=13)
    assert api.find("mark_msg_as_read") == []
    assert last_sent(api) == original_mod.HELP_TEXT
    assert "\\n" not in original_mod.HELP_TEXT
    assert original_mod.HELP_TEXT.splitlines()[0] == "消息解析帮助"
    assert len(plugin._pending) == 1

    # Step two: raw (untrimmed) message is cq_encode'd.
    raw = "a[b],c&d <tag>"
    api.clear()
    await send_to(plugin, raw, uid=uid, mid=14)
    assert api.calls[0] == ("mark_msg_as_read", {"message_id": 14})
    assert last_sent(api) == "a&#91;b&#93;&#44;c&amp;d <tag>"
    assert plugin._pending == {}

    # State cleared: plain messages are ignored again.
    api.clear()
    await send_to(plugin, "plain", uid=uid, mid=15)
    assert api.calls == []

    # Any raw ".original" prefix arms the flow; attached text is not parsed.
    api.clear()
    await send_to(plugin, ".originalfoo", uid=uid, mid=16)
    assert last_sent(api) == "Please send your message."
    api.clear()
    await send_to(plugin, ".original.help", uid=uid, mid=17)
    assert last_sent(api) == original_mod.HELP_TEXT
    assert len(plugin._pending) == 1

    # Direct help never touches pending state or mark-read.
    api.clear()
    await send_to(plugin, ".original.help", uid=20004, mid=18)
    assert last_sent(api) == original_mod.HELP_TEXT
    assert api.find("mark_msg_as_read") == []

    assert await plugin.help(None) == original_mod.HELP_SHORT
    assert await plugin.reload_state(None) is False


async def test_original_pending_is_scoped_and_expires(tmp_path: Path):
    env = await make_env(tmp_path, "original")
    api, plugin = env.api, env.plugin
    uid = 20002

    await send_to(plugin, ".original", uid=uid, gid=30001, mid=20)
    assert last_sent(api) == "Please send your message."

    # Other chats do not consume or clear the group-1 pending state.
    api.clear()
    await send_to(plugin, "secret group", uid=uid, gid=30002, mid=21)
    await send_to(plugin, "secret private", message_type="private", uid=uid, mid=22)
    assert api.calls == []
    assert len(plugin._pending) == 1

    # Same chat completes the parse.
    api.clear()
    await send_to(plugin, "a[b]", uid=uid, gid=30001, mid=23)
    assert last_sent(api) == "a&#91;b&#93;"

    # A private flow is independent from groups and from other chats.
    api.clear()
    await send_to(plugin, ".original", message_type="private", uid=uid, mid=24)
    assert last_sent(api) == "Please send your message."
    api.clear()
    await send_to(plugin, "group plain", uid=uid, gid=30001, mid=25)
    assert api.calls == []
    api.clear()
    await send_to(plugin, "x,y", message_type="private", uid=uid, mid=26)
    assert last_sent(api) == "x&#44;y"

    # Expired pending state never swallows a later message.
    api.clear()
    await send_to(plugin, ".original", uid=uid, gid=30001, mid=27)
    assert last_sent(api) == "Please send your message."
    for key in list(plugin._pending):
        plugin._pending[key] = 0.0
    api.clear()
    await send_to(plugin, "late message", uid=uid, gid=30001, mid=28)
    assert api.calls == []
    assert plugin._pending == {}

    # Re-arming after expiry works normally.
    api.clear()
    await send_to(plugin, ".original", uid=uid, gid=30001, mid=29)
    assert last_sent(api) == "Please send your message."
    assert len(plugin._pending) == 1


# ======================================================================= luck
async def test_mt19937_libstdcxx_vectors_and_uniform_rejection():
    # Documented cppreference vector for std::mt19937(5489).
    gen = luck_mod.MT19937(5489)
    assert [gen.next_uint32() for _ in range(5)] == [
        3499211612,
        581869302,
        3890346734,
        3586334585,
        545404204,
    ]
    # C++ standard requirement: the 10000th consecutive invocation for the
    # default seed 5489 must be 4123659995.
    gen = luck_mod.MT19937(5489)
    for _ in range(9999):
        gen.next_uint32()
    assert gen.next_uint32() == 4123659995
    # Seeding uses the low 32 bits of the seed.
    assert luck_mod.MT19937((1 << 32) + 5489).next_uint32() == 3499211612

    # GCC 12 libstdc++ draws from seed 5489:
    #   x = 3499211612; product = x * 100 = 349921161200
    #   low = product & 0xffffffff = 2028810224 >= 100 -> accepted
    #   result = (product >> 32) + 1 = 81 + 1 = 82
    assert luck_mod.luck_value(0, 5489) == 82
    assert luck_mod.uniform_int_1_100(luck_mod.MT19937(5489)) == 82

    class FakeRng:
        def __init__(self, values: list[int]) -> None:
            self.values = list(values)

        def __call__(self) -> int:
            return self.values.pop(0)

    inv25 = pow(25, -1, 1 << 30)
    # 100*x mod 2**32 == 4 for x = 25^-1 mod 2**30: below 96, so rejected.
    x_reject = inv25 % (1 << 30)
    assert (100 * x_reject) & 0xFFFFFFFF == 4
    y = 0x12345678
    assert (100 * y) & 0xFFFFFFFF >= 100
    assert luck_mod.uniform_int_1_100(FakeRng([x_reject, y])) == ((y * 100) >> 32) + 1

    # Low word 92 (< 96) is also rejected; low word 96 (== threshold) is not.
    x_92 = (23 * inv25) % (1 << 30)
    assert (100 * x_92) & 0xFFFFFFFF == 92
    y2 = 0xFFFFFFFF
    assert luck_mod.uniform_int_1_100(FakeRng([x_92, y2])) == ((y2 * 100) >> 32) + 1
    x_96 = (24 * inv25) % (1 << 30)
    assert (100 * x_96) & 0xFFFFFFFF == 96
    assert luck_mod.uniform_int_1_100(FakeRng([x_96])) == ((x_96 * 100) >> 32) + 1

    # Beijing date (UTC+8) and its rollover at 16:00 UTC.
    assert luck_mod.beijing_date_int(datetime(2024, 12, 31, 15, 59, tzinfo=UTC)) == 20241231
    assert luck_mod.beijing_date_int(datetime(2024, 12, 31, 16, 0, tzinfo=UTC)) == 20250101
    assert (
        luck_mod.beijing_date_int(
            datetime(2024, 12, 31, 23, 30, tzinfo=timezone(timedelta(hours=-5)))
        )
        == 20250101
    )
    # Naive datetimes are interpreted as UTC.
    assert luck_mod.beijing_date_int(datetime(2024, 12, 31, 16, 0)) == 20250101


async def test_luck_aliases_reply_format_and_beijing_clock(tmp_path: Path):
    env = await make_env(tmp_path, "luck")
    api, plugin = env.api, env.plugin
    fixed = datetime(2025, 1, 1, 12, 0, tzinfo=UTC)  # 20:00 in Beijing
    plugin.now = lambda: fixed
    expected = luck_mod.luck_value(20002, 20250101)
    assert expected == 2  # anchored by the MT19937/Lemire vectors above

    for alias in ["jrrp", ".jrrp", "今日人品", ".今日人品"]:
        api.clear()
        await send_to(plugin, f"  {alias} \t", uid=20002, gid=30001, mid=555)
        assert api.sent_texts() == [f"[CQ:reply,id=555]你今天的人品值是{expected}"]
        sent = api.sent()[0]
        assert sent["group_id"] == 30001
        assert sent["user_id"] == 20002

    for text in ["jrrp!", "JRRP", "jrrp x", "今日人品值", ""]:
        api.clear()
        await send_to(plugin, text, uid=20002, mid=556)
        assert api.sent() == []

    # Same user and date always give the same value.
    api.clear()
    await send_to(plugin, "jrrp", uid=20002, mid=557)
    assert last_sent(api) == f"[CQ:reply,id=557]你今天的人品值是{expected}"

    # Beijing date rollover changes the seed at 16:00 UTC.
    plugin.now = lambda: datetime(2024, 12, 31, 15, 59, tzinfo=UTC)
    api.clear()
    await send_to(plugin, "jrrp", uid=20002, mid=558)
    assert last_sent(api) == (
        f"[CQ:reply,id=558]你今天的人品值是{luck_mod.luck_value(20002, 20241231)}"
    )
    plugin.now = lambda: datetime(2024, 12, 31, 16, 0, tzinfo=UTC)
    api.clear()
    await send_to(plugin, "jrrp", uid=20002, mid=559)
    assert last_sent(api) == f"[CQ:reply,id=559]你今天的人品值是{expected}"

    # A large user id whose seed is congruent to 5489 mod 2**32 must yield the
    # documented vector 82 end to end.
    plugin.now = lambda: fixed
    huge_uid = (5489 - 20250101) % (1 << 32)
    api.clear()
    await send_to(plugin, "jrrp", uid=huge_uid, mid=560)
    assert last_sent(api) == "[CQ:reply,id=560]你今天的人品值是82"

    assert await plugin.help(None) == "今日人品：查看今天的人品值"
    assert await plugin.reload_state(None) is False


# ======================================================================= fudu
async def test_fudu_group_repeat_at_five_ignores_bot_and_other_chats(tmp_path: Path):
    env = await make_env(tmp_path, "fudu")
    api, plugin = env.api, env.plugin
    gid, uid = 30001, 20002

    # Private messages never count.
    for i in range(6):
        await send_to(plugin, "p", message_type="private", uid=uid, mid=100 + i)
    assert api.calls == []

    # First four group messages do nothing.
    for i in range(4):
        api.clear()
        await send_to(plugin, "233", uid=uid, gid=gid, mid=10 + i)
        assert api.calls == []

    # Bot messages are ignored and do not reset the count.
    api.clear()
    await send_to(plugin, "bot said something else", uid=10000, gid=gid, mid=99)
    assert api.calls == []

    # Fifth consecutive user message: mark read, then echo.
    api.clear()
    await send_to(plugin, "233", uid=uid, gid=gid, mid=20)
    assert api.actions() == ["mark_msg_as_read", "send_msg"]
    assert api.calls[0][1] == {"message_id": 20}
    sent = api.sent()[0]
    assert sent["message"] == "233"
    assert sent["message_type"] == "group"
    assert sent["group_id"] == gid
    assert sent["user_id"] == uid

    # Sixth identical message does not trigger again.
    api.clear()
    await send_to(plugin, "233", uid=uid, gid=gid, mid=21)
    assert api.calls == []

    # A different message resets the counter; five consecutive trigger once.
    api.clear()
    await send_to(plugin, "next", uid=uid, gid=gid, mid=22)
    for i in range(3):
        await send_to(plugin, "next", uid=uid, gid=gid, mid=23 + i)
    assert api.calls == []
    await send_to(plugin, "next", uid=uid, gid=gid, mid=26)
    assert [action for action, _ in api.calls] == ["mark_msg_as_read", "send_msg"]

    # Per-group state: group 30002 reaches five independently, and a message
    # in group 30001 does not disturb it.
    for i in range(4):
        await send_to(plugin, "233", uid=uid, gid=30002, mid=30 + i)
    api.clear()
    await send_to(plugin, "233", uid=uid, gid=gid, mid=35)  # reset in 30001
    await send_to(plugin, "233", uid=uid, gid=gid, mid=36)  # count two
    assert api.calls == []
    api.clear()
    await send_to(plugin, "233", uid=uid, gid=30002, mid=34)  # fifth in 30002
    assert api.actions() == ["mark_msg_as_read", "send_msg"]
    assert api.sent()[0]["group_id"] == 30002

    # Echo goes through BotFacade.send, which trims ASCII whitespace.
    api.clear()
    for i in range(4):
        await send_to(plugin, "  hi  ", uid=uid, gid=30003, mid=40 + i)
    await send_to(plugin, "  hi  ", uid=uid, gid=30003, mid=44)
    assert api.sent()[0]["message"] == "hi"

    assert await plugin.help(None) == ""
    assert await plugin.reload_state(None) is False


# ======================================================================= hhsh
async def test_hhsh_request_formatting_and_reply_lines(tmp_path: Path):
    env = await make_env(tmp_path, "hhsh")
    api, http, plugin = env.api, env.http, env.plugin
    response = [
        {"name": "yyds", "trans": ["永远的神", "永远滴神"]},
        {"name": "xswl", "inputting": ["笑死我了", "吓死我了"]},
        {"name": "abc", "inputting": []},
        {"name": "def", "trans": None},
        {"name": "ghi", "trans": []},
        {"name": "jkl"},
    ]
    http.post_handler = lambda url, payload: json.dumps(response, ensure_ascii=False)

    await send_to(plugin, "hhsh yyds", uid=20002, gid=30001, mid=77)
    assert api.calls[0] == ("mark_msg_as_read", {"message_id": 77})
    assert http.posts == [
        {
            "url": "https://lab.magiconch.com/api/nbnhhsh/guess",
            "json": {"text": "yyds"},
        }
    ]
    expected = (
        "yyds是：\n永远的神 永远滴神 \n"
        "xswl有可能是：\n笑死我了 吓死我了 \n"
        "abc尚未录入\n"
        "def未收录\n"
        "ghi是：\n\n"
        "jkl未收录"
    )
    assert api.sent_texts() == [expected]
    sent = last_sent(api)
    assert "\\n" not in sent
    # Each candidate word is followed by a space; line-final spaces survive
    # because only the end of the whole message is trimmed by send().
    assert "永远滴神 \n" in sent

    # Multiple query words are cleaned and comma separated (no leading comma).
    api.clear()
    http.posts.clear()
    await send_to(plugin, "hhsh  yyds   xswl ", uid=20002, mid=78)
    assert http.posts[-1]["json"] == {"text": "yyds,xswl"}

    # Exactly "hhsh " is the short usage; no HTTP call is made.
    api.clear()
    http.posts.clear()
    http.post_handler = lambda url, payload: "[]"
    await send_to(plugin, "hhsh ", uid=20002, mid=79)
    assert api.calls[0] == ("mark_msg_as_read", {"message_id": 79})
    assert last_sent(api) == "首字母缩写识别： hhsh + 缩写"
    assert http.posts == []

    # Without the trailing space it is not a command at all.
    api.clear()
    await send_to(plugin, "hhsh", uid=20002, mid=80)
    assert api.calls == []

    # Empty result: mark read is the only API call, nothing is sent.
    api.clear()
    http.posts.clear()
    await send_to(plugin, "hhsh yyds", uid=20002, mid=81)
    assert api.actions() == ["mark_msg_as_read"]
    assert http.posts[-1]["json"] == {"text": "yyds"}

    assert await plugin.help(None) == "首字母缩写识别： hhsh+缩写"


async def test_hhsh_api_failures_and_optional_config(tmp_path: Path):
    env = await make_env(tmp_path, "hhsh")
    api, http, plugin = env.api, env.http, env.plugin
    config_path = env.config_path / "hhsh.json"
    assert not config_path.exists()

    # Default endpoint, config file is not created implicitly.
    http.post_handler = lambda url, payload: "[]"
    await send_to(plugin, "hhsh yyds", uid=20002, mid=90)
    assert http.posts[-1]["url"] == "https://lab.magiconch.com/api/nbnhhsh/guess"
    assert not config_path.exists()

    # Transport failure.
    http.post_handler = lambda url, payload: RuntimeError("network down")
    api.clear()
    await send_to(plugin, "hhsh yyds", uid=20002, mid=91)
    assert api.sent_texts() == ["failed to connect to hhsh"]

    # Invalid JSON.
    http.post_handler = lambda url, payload: "not json"
    api.clear()
    await send_to(plugin, "hhsh yyds", uid=20002, mid=92)
    assert api.sent_texts() == ["failed to connect to hhsh"]

    # Unexpected object shape.
    http.post_handler = lambda url, payload: json.dumps({"error": "nope"})
    api.clear()
    await send_to(plugin, "hhsh yyds", uid=20002, mid=93)
    assert api.sent_texts() == ["failed to connect to hhsh"]

    # A single named entry object is accepted leniently.
    http.post_handler = lambda url, payload: json.dumps(
        {"name": "yyds", "trans": ["永远的神"]}, ensure_ascii=False
    )
    api.clear()
    await send_to(plugin, "hhsh yyds", uid=20002, mid=94)
    assert api.sent_texts() == ["yyds是：\n永远的神"]

    # Optional config api_base is loaded lazily after reload_state.
    config_path.write_text(
        json.dumps({"api_base": "http://127.0.0.1:9999/prefix/"}), encoding="utf-8"
    )
    assert await plugin.reload_state(None) is True
    http.post_handler = lambda url, payload: "[]"
    http.posts.clear()
    await send_to(plugin, "hhsh abc", uid=20002, mid=95)
    assert http.posts[-1]["url"] == "http://127.0.0.1:9999/prefix/api/nbnhhsh/guess"

    # Full api_url override.
    config_path.write_text(
        json.dumps({"api_url": "http://127.0.0.1:9999/custom/guess"}),
        encoding="utf-8",
    )
    assert await plugin.reload_state(None) is True
    http.posts.clear()
    await send_to(plugin, "hhsh abc", uid=20002, mid=96)
    assert http.posts[-1]["url"] == "http://127.0.0.1:9999/custom/guess"

    # Invalid api_base falls back to the default with a warning, no crash.
    config_path.write_text(json.dumps({"api_base": "not-a-url"}), encoding="utf-8")
    assert await plugin.reload_state(None) is True
    http.posts.clear()
    await send_to(plugin, "hhsh abc", uid=20002, mid=97)
    assert http.posts[-1]["url"] == "https://lab.magiconch.com/api/nbnhhsh/guess"

    # Invalid config JSON falls back to the default without crashing.
    config_path.write_text("{broken", encoding="utf-8")
    assert await plugin.reload_state(None) is True
    http.posts.clear()
    await send_to(plugin, "hhsh abc", uid=20002, mid=98)
    assert http.posts[-1]["url"] == "https://lab.magiconch.com/api/nbnhhsh/guess"


# ================================================================ integration
async def test_chat_plugins_load_and_dispatch_through_runtime(fake_onebot, tmp_path: Path):
    config = AppConfig()
    config.onebot.api_base = fake_onebot.api_base
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.listen_port = 0
    config.onebot.request_timeout = 5.0
    config.admin.operators = [10001]
    config.recovery.enabled = False

    enabled = ["responder", "randomReply", "original", "luck", "fudu", "hhsh"]
    registry = RuntimePaths.at(tmp_path).core_data_dir / "plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        json.dumps({"version": 1, "enabled": enabled, "external": {}}),
        encoding="utf-8",
    )

    runtime = BotRuntime(RuntimePaths.at(tmp_path), config)
    await runtime.start()
    try:
        assert set(enabled) <= set(runtime.manager.active)
        assert "responder" in runtime.backup.snapshot()
        for name in enabled:
            loaded = runtime.manager.active[name]
            assert loaded.plugin.name == name
            if name == "responder":
                assert loaded.ctx.resource_dir == (tmp_path / "resource" / "reply").resolve()

        fake_onebot.roles[(30001, 20001)] = "admin"
        fake_onebot.roles[(30001, 20002)] = "member"

        # responder add + trigger with {{username}}
        fake_onebot.clear()
        await runtime.submit_event(
            group_event("reply.add hello hi {{username}}", uid=20001, mid=901)
        )
        assert fake_onebot.find("send_msg", group_id=30001)[-1]["message"] == "添加成功"
        fake_onebot.clear()
        await runtime.submit_event(group_event("hello", uid=20002, mid=902))
        assert (
            fake_onebot.find("send_msg", group_id=30001, user_id=20002)[-1]["message"]
            == "hi nick20002"
        )

        # luck
        fake_onebot.clear()
        await runtime.submit_event(group_event("jrrp", uid=20002, mid=903))
        luck_reply = fake_onebot.find("send_msg", group_id=30001, user_id=20002)[-1]["message"]
        assert luck_reply.startswith("[CQ:reply,id=903]你今天的人品值是")
        value = int(luck_reply.rsplit("是", 1)[-1])
        assert 1 <= value <= 100
        allowed_dates = {
            luck_mod.beijing_date_int(now)
            for now in (
                datetime.now(UTC) - timedelta(days=1),
                datetime.now(UTC),
                datetime.now(UTC) + timedelta(days=1),
            )
        }
        assert value in {luck_mod.luck_value(20002, date_int) for date_int in allowed_dates}

        # original two-step
        fake_onebot.clear()
        await runtime.submit_event(group_event(".original", uid=20003, mid=904))
        assert (
            fake_onebot.find("send_msg", group_id=30001)[-1]["message"]
            == "Please send your message."
        )
        await runtime.submit_event(group_event("x[y]", uid=20003, mid=905))
        assert fake_onebot.find("send_msg", group_id=30001)[-1]["message"] == "x&#91;y&#93;"

        # fudu reaches five in a separate group
        fake_onebot.clear()
        for mid in range(910, 916):
            await runtime.submit_event(group_event("复读", uid=20004, gid=30002, mid=mid))
        echo = fake_onebot.find("send_msg", group_id=30002, user_id=20004)
        assert len(echo) == 1 and echo[0]["message"] == "复读"
        assert fake_onebot.find("mark_msg_as_read", message_id=914)

        # hhsh with the external call mocked in-process
        posted: list[tuple[str, Any]] = []

        async def fake_post(url: str, **kwargs: Any) -> str:
            posted.append((url, kwargs.get("json")))
            return json.dumps([{"name": "yyds", "trans": ["永远的神"]}], ensure_ascii=False)

        runtime.http.post = fake_post  # type: ignore[method-assign]
        fake_onebot.clear()
        await runtime.submit_event(group_event("hhsh yyds", uid=20003, mid=916))
        assert posted == [("https://lab.magiconch.com/api/nbnhhsh/guess", {"text": "yyds"})]
        assert (
            fake_onebot.find("send_msg", group_id=30001, user_id=20003)[-1]["message"]
            == "yyds是：\n永远的神"
        )

        # randomReply: add 100% rule then auto reply
        fake_onebot.clear()
        await runtime.submit_event(group_event("rp.add 40001 100 auto reply", uid=20001, mid=917))
        assert (
            fake_onebot.find("send_msg", group_id=30001)[-1]["message"]
            == "Reply added successfully."
        )
        fake_onebot.clear()
        await runtime.submit_event(group_event("trigger auto reply", uid=40001, mid=918))
        assert (
            fake_onebot.find("send_msg", group_id=30001, user_id=40001)[-1]["message"]
            == "auto reply"
        )

        assert (tmp_path / "config" / "plugins" / "responder" / "responder.json").is_file()
        assert (tmp_path / "config" / "plugins" / "randomReply" / "randomReply.json").is_file()
    finally:
        await runtime.stop()
