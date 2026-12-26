"""Tests for the social default plugins ported from shinxbot2-plugins.

Covers auto_approve, warn_recorder, op_gray, recall, informer, memberchangef
and birthday against the real Python runtime with an in-process FakeOneBot.
All clocks and debounce timers are injected/frozen so no test waits for real
minutes or talks to the network.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from conftest import FakeOneBot, wait_until

from shinxbot import HelpLevel, MsgMeta, Plugin
from shinxbot.config import AppConfig
from shinxbot.internal import InternalType, make_internal_message
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime
from shinxbot_plugins.birthday import date_between
from shinxbot_plugins.informer import parse_time_pattern

TZ = ZoneInfo("Asia/Shanghai")
OP = 10001


# --------------------------------------------------------------------------- helpers
def make_config(fake: FakeOneBot, operators: list[int] | None = None) -> AppConfig:
    config = AppConfig()
    config.onebot.api_base = fake.api_base
    config.onebot.listen_port = 0
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.request_timeout = 5.0
    config.admin.operators = operators or [OP]
    config.recovery.enabled = False
    return config


async def start_runtime(fake: FakeOneBot, root: Path, plugins: list[str]) -> BotRuntime:
    """Start a runtime that enables only ``plugins`` (isolated registry)."""

    paths = RuntimePaths.at(root)
    core = root / "data" / "core"
    core.mkdir(parents=True, exist_ok=True)
    (core / "plugins.json").write_text(
        json.dumps({"version": 1, "enabled": list(plugins), "external": {}}),
        encoding="utf-8",
    )
    runtime = BotRuntime(paths, make_config(fake))
    await runtime.start()
    return runtime


def add_member(
    fake: FakeOneBot,
    gid: int,
    uid: int,
    role: str = "member",
    nickname: str | None = None,
    card: str = "",
) -> None:
    fake.roles[(gid, uid)] = role
    if nickname is not None:
        fake.nicknames[uid] = nickname
    if card:
        fake.cards[(gid, uid)] = card


def group_event(text: str, *, uid: int, gid: int, mid: int = 2) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": gid,
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


def private_event(text: str, *, uid: int, mid: int = 1) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


def last_message(fake: FakeOneBot, **filters: Any) -> str:
    found = fake.find("send_msg", **filters)
    assert found, f"no send_msg matching {filters}: {fake.sent_messages()}"
    return found[-1]["message"]


def write_json_file(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def read_json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- exports
@pytest.mark.parametrize(
    "name",
    [
        "auto_approve",
        "warn_recorder",
        "op_gray",
        "recall",
        "informer",
        "memberchangef",
        "birthday",
    ],
)
def test_social_plugin_packages_export_plugin(name: str) -> None:
    module = importlib.import_module(f"shinxbot_plugins.{name}")
    plugin_cls = module.PLUGIN
    assert isinstance(plugin_cls, type)
    assert issubclass(plugin_cls, Plugin)
    assert plugin_cls.name == name
    assert plugin_cls.kind == "function"
    assert plugin_cls.description


# --------------------------------------------------------------------------- auto_approve
APPROVE_USAGE = (
    "Approve controls (OP only):\n"
    "approve.help\n"
    "approve.status\n"
    "approve.friend on|off\n"
    "approve.invite on|off"
)


async def test_auto_approve_internal_requests_and_op_commands(fake_onebot, tmp_path):
    runtime = await start_runtime(fake_onebot, tmp_path, ["auto_approve"])
    try:
        cfg = tmp_path / "config/plugins/auto_approve/auto_approve.json"
        assert read_json_file(cfg) == {"auto_friend": True, "auto_group_invite": True}
        fake_onebot.clear()

        # Internal friend request: flag is trimmed and approved with sub_type add.
        await runtime.submit_event(
            make_internal_message(InternalType.APPROVE_FRIEND_REQUEST, " friend-flag ", 0, 20001)
        )
        assert fake_onebot.find("set_friend_add_request") == [
            {"flag": "friend-flag", "sub_type": "add", "approve": True}
        ]
        assert fake_onebot.sent_messages() == []

        # Internal group invitation.
        await runtime.submit_event(
            make_internal_message(
                InternalType.APPROVE_GROUP_INVITE, "  invite flag  ", 30001, 20001
            )
        )
        assert fake_onebot.find("set_group_add_request") == [
            {"flag": "invite flag", "sub_type": "invite", "approve": True}
        ]

        # Empty flags and unrelated internal ids do nothing (no invalid approvals).
        fake_onebot.clear()
        await runtime.submit_event(make_internal_message(1001, "   ", 0, 20001))
        await runtime.submit_event(make_internal_message(1002, "", 30001, 20001))
        await runtime.submit_event(make_internal_message(1000, "flag", 30001, 20001))
        assert fake_onebot.calls == []

        # OP controls: help/usage/status/switch parsing.
        fake_onebot.clear()
        await runtime.submit_event(private_event("approve.help", uid=OP))
        assert last_message(fake_onebot, user_id=OP) == APPROVE_USAGE
        await runtime.submit_event(private_event("approve", uid=OP))
        assert last_message(fake_onebot, user_id=OP) == APPROVE_USAGE
        await runtime.submit_event(private_event("approve.status", uid=OP))
        assert last_message(fake_onebot, user_id=OP) == "auto friend: on\nauto invite: on"

        await runtime.submit_event(private_event("approve.friend off", uid=OP))
        assert last_message(fake_onebot, user_id=OP) == "auto friend set to: off"
        assert read_json_file(cfg) == {"auto_friend": False, "auto_group_invite": True}

        await runtime.submit_event(private_event("approve.invite 0", uid=OP))
        assert last_message(fake_onebot, user_id=OP) == "auto invite set to: off"
        assert read_json_file(cfg) == {"auto_friend": False, "auto_group_invite": False}

        await runtime.submit_event(private_event("approve.status", uid=OP))
        assert last_message(fake_onebot, user_id=OP) == "auto friend: off\nauto invite: off"

        await runtime.submit_event(private_event("approve.friend maybe", uid=OP))
        assert last_message(fake_onebot, user_id=OP) == "Invalid value. Use: on|off"
        assert read_json_file(cfg)["auto_friend"] is False

        await runtime.submit_event(private_event("approve.friend true", uid=OP))
        assert last_message(fake_onebot, user_id=OP) == "auto friend set to: on"

        # Disabled invite is not approved; enabled friend still is.
        fake_onebot.clear()
        await runtime.submit_event(make_internal_message(1001, "f2", 0, 20001))
        assert fake_onebot.find("set_friend_add_request")[-1]["flag"] == "f2"
        await runtime.submit_event(make_internal_message(1002, "i2", 30001, 20001))
        assert fake_onebot.find("set_group_add_request") == []

        # Non-OP users are ignored silently (the C++ require_op middleware).
        fake_onebot.clear()
        await runtime.submit_event(private_event("approve.status", uid=20001))
        await runtime.submit_event(group_event("approve.friend on", uid=20001, gid=30001))
        assert fake_onebot.calls == []
        assert read_json_file(cfg)["auto_friend"] is True

        # Unknown/extra text for an OP is not an approve command.
        await runtime.submit_event(private_event("approve.status extra", uid=OP))
        await runtime.submit_event(private_event("hello", uid=OP))
        assert fake_onebot.calls == []

        # OP in a group chat is allowed too (bot OP == is_op).
        await runtime.submit_event(group_event("approve.status", uid=OP, gid=30001))
        assert last_message(fake_onebot, group_id=30001) == "auto friend: on\nauto invite: off"

        # reload_state re-reads the JSON file.
        write_json_file(cfg, {"auto_friend": False, "auto_group_invite": True})
        result = await runtime.manager.reload_state("auto_approve")
        assert result.ok
        fake_onebot.clear()
        await runtime.submit_event(make_internal_message(1001, "f3", 0, 20001))
        assert fake_onebot.find("set_friend_add_request") == []
        await runtime.submit_event(make_internal_message(1002, "i3", 30001, 20001))
        assert fake_onebot.find("set_group_add_request")[-1]["flag"] == "i3"

        # Corrupt reload reports failure and keeps the working switches.
        cfg.write_text("{broken", encoding="utf-8")
        result = await runtime.manager.reload_state("auto_approve")
        assert not result.ok
        assert "重载 auto_approve 配置失败" in result.message
        fake_onebot.clear()
        await runtime.submit_event(make_internal_message(1002, "i4", 30001, 20001))
        assert fake_onebot.find("set_group_add_request")[-1]["flag"] == "i4"

        # Help is visible only to a bot OP in private chat.
        plugin = runtime.manager.active["auto_approve"].plugin
        expected_help = "approve: OP-only auto approve controls. Use approve.help for full usage."
        assert await plugin.help(MsgMeta("private", OP, 0, 0), HelpLevel.BOT_ADMIN) == expected_help
        assert await plugin.help(MsgMeta("private", OP, 0, 0), HelpLevel.PUBLIC_ONLY) == ""
        assert await plugin.help(MsgMeta("group", OP, 30001, 0), HelpLevel.BOT_ADMIN) == ""
        assert await plugin.help(MsgMeta("private", 20001, 0, 0), HelpLevel.BOT_ADMIN) == ""
        assert await plugin.help(None, HelpLevel.BOT_ADMIN) == ""
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- warn_recorder
WARN_USAGE = "参数错误。请使用 /warn [qq] [msg] 格式"
WARN_CLEAR_USAGE = "参数错误。请使用 /warn.clear [qq] 格式"
WARN_DEL_USAGE = "参数错误。请使用 /warn.del [qq] [index] 格式"
WARN_INDEX_RANGE = "参数错误。索引超出范围"


async def test_warn_recorder_add_delete_clear_and_reload(fake_onebot, tmp_path):
    gid = 30001
    admin, member, target = 20003, 20001, 500
    add_member(fake_onebot, gid, admin, "admin", "Admin")
    add_member(fake_onebot, gid, member, "member", "Member")
    add_member(fake_onebot, gid, target, "member", "Bob", card="BobCard")
    add_member(fake_onebot, gid, 600, "member", "Carol")
    runtime = await start_runtime(fake_onebot, tmp_path, ["warn_recorder"])
    try:
        path = tmp_path / "data/plugins/warn_recorder/warns.json"
        fake_onebot.clear()

        # Members (non group-admins) are ignored completely, even for clear.
        await runtime.submit_event(group_event("/warn 500 spam", uid=member, gid=gid))
        await runtime.submit_event(group_event("/warn.clear 500", uid=member, gid=gid))
        assert fake_onebot.sent_messages() == []
        assert fake_onebot.find("send_msg") == []
        assert not path.exists()

        # Usage errors.
        await runtime.submit_event(group_event("/warn", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == WARN_USAGE
        await runtime.submit_event(group_event("/warn 500", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == WARN_USAGE
        await runtime.submit_event(group_event("/warn [CQ:at,qq=500", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == WARN_USAGE

        # First warning: formatted with card name and persisted.
        await runtime.submit_event(group_event("/warn 500 刷屏", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "已警告 BobCard 1 次\n1. 刷屏"
        assert read_json_file(path) == {"30001": {"500": ["刷屏"]}}

        # CQ-at target and multiple warnings keep numbered formatting.
        await runtime.submit_event(
            group_event("/warn [CQ:at,qq=500] second warning", uid=admin, gid=gid)
        )
        assert (
            last_message(fake_onebot, group_id=gid)
            == "已警告 BobCard 2 次\n1. 刷屏\n2. second warning"
        )
        # Empty reason after a bracketed target is accepted like the original.
        await runtime.submit_event(group_event("/warn [CQ:at,qq=500]", uid=admin, gid=gid))
        assert (
            last_message(fake_onebot, group_id=gid)
            == "已警告 BobCard 3 次\n1. 刷屏\n2. second warning\n3."
        )
        assert read_json_file(path) == {"30001": {"500": ["刷屏", "second warning", ""]}}

        # Index validation never corrupts state or writes out of range.
        for bad in (
            "/warn.del 500 0",
            "/warn.del 500 9",
            "/warn.del 500 -1",
        ):
            await runtime.submit_event(group_event(bad, uid=admin, gid=gid))
            assert last_message(fake_onebot, group_id=gid) == WARN_INDEX_RANGE
        for bad in (
            "/warn.del",
            "/warn.del 500",
            "/warn.del 500 abc",
            "/warn.del 500 18446744073709551616",
            "/warn.del [CQ:at,qq=500",
            "/warn.del [CQ:at,qq=500]",
        ):
            await runtime.submit_event(group_event(bad, uid=admin, gid=gid))
            assert last_message(fake_onebot, group_id=gid) == WARN_DEL_USAGE
        assert read_json_file(path) == {"30001": {"500": ["刷屏", "second warning", ""]}}

        # Deleting by 1-based index.
        await runtime.submit_event(group_event("/warn.del 500 2", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "已删除该条警告记录"
        assert read_json_file(path) == {"30001": {"500": ["刷屏", ""]}}

        # Bracket form without a space: "[CQ:at,qq=500]2".
        await runtime.submit_event(group_event("/warn.del [CQ:at,qq=500]2", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "已删除该条警告记录"
        assert read_json_file(path) == {"30001": {"500": ["刷屏"]}}

        # Unknown subcommands are silently ignored (as in cmd_try_dispatch).
        fake_onebot.clear()
        await runtime.submit_event(group_event("/warn.nope 500", uid=admin, gid=gid))
        assert fake_onebot.sent_messages() == []

        # Clear: invalid id -> usage hint; valid id removes the user entry.
        await runtime.submit_event(group_event("/warn.clear abc", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == WARN_CLEAR_USAGE
        await runtime.submit_event(group_event("/warn.clear 500", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "已清除该用户的警告记录"
        assert read_json_file(path) == {"30001": {}}

        # Two users in the same group.
        await runtime.submit_event(group_event("/warn 500 one", uid=admin, gid=gid))
        await runtime.submit_event(group_event("/warn 600 two", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "已警告 Carol 1 次\n1. two"
        assert read_json_file(path) == {"30001": {"500": ["one"], "600": ["two"]}}

        # reload_state picks up external edits.
        write_json_file(path, {"30001": {"600": ["外部修改"]}})
        result = await runtime.manager.reload_state("warn_recorder")
        assert result.ok
        fake_onebot.clear()
        await runtime.submit_event(group_event("/warn 600 three", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "已警告 Carol 2 次\n1. 外部修改\n2. three"
        assert read_json_file(path) == {"30001": {"600": ["外部修改", "three"]}}

        # Corrupt state: reload fails closed and keeps in-memory warnings.
        path.write_text("{oops", encoding="utf-8")
        result = await runtime.manager.reload_state("warn_recorder")
        assert not result.ok
        fake_onebot.clear()
        await runtime.submit_event(group_event("/warn 600 four", uid=admin, gid=gid))
        assert (
            last_message(fake_onebot, group_id=gid)
            == "已警告 Carol 3 次\n1. 外部修改\n2. three\n3. four"
        )
        assert read_json_file(path) == {"30001": {"600": ["外部修改", "three", "four"]}}

        # Help levels and triggers.
        plugin = runtime.manager.active["warn_recorder"].plugin
        admin_meta = MsgMeta("group", admin, gid, 0)
        member_meta = MsgMeta("group", member, gid, 0)
        assert (
            await plugin.help(admin_meta, HelpLevel.GROUP_ADMIN)
            == "用户警告记录。管理使用 /warn qq msg"
        )
        assert await plugin.help(admin_meta, HelpLevel.PUBLIC_ONLY) == "用户警告记录。"
        assert await plugin.help(member_meta, HelpLevel.GROUP_ADMIN) == "用户警告记录。"
        assert (
            await plugin.help(MsgMeta("group", OP, gid, 0), HelpLevel.GROUP_ADMIN)
            == "用户警告记录。"
        )
        assert await plugin.help(None) == "用户警告记录。"

        # Private /warn is not handled (original requires group admin role in a group).
        fake_onebot.clear()
        await runtime.submit_event(private_event("/warn 500 x", uid=admin))
        await runtime.submit_event(group_event("warn 500 x", uid=admin, gid=gid))
        assert fake_onebot.calls == []
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- op_gray
GRAY_INVALID_TARGET = "无法识别目标用户，请使用 加入灰名单 @xxx"


async def test_op_gray_first_warning_second_kick_and_failures(fake_onebot, tmp_path):
    gid = 30001
    admin, member, first, second = 20003, 20001, 500, 501
    add_member(fake_onebot, gid, admin, "admin", "Admin")
    add_member(fake_onebot, gid, member, "member", "Member")
    add_member(fake_onebot, gid, first, "member", "Gray")
    add_member(fake_onebot, gid, second, "member", "GrayTwo")
    runtime = await start_runtime(fake_onebot, tmp_path, ["op_gray"])
    try:
        path = tmp_path / "data/plugins/op_gray/g_list.json"
        fake_onebot.clear()

        # Non-admin members cannot trigger the gray list.
        await runtime.submit_event(group_event("加入灰名单 [CQ:at,qq=501]", uid=member, gid=gid))
        assert fake_onebot.sent_messages() == []
        assert fake_onebot.find("set_group_kick") == []
        assert not path.exists()

        # First occurrence warns in the group and records the target.
        await runtime.submit_event(group_event("加入灰名单 [CQ:at,qq=500]", uid=admin, gid=gid))
        assert fake_onebot.sent_messages() == [
            {
                "message": "将 Gray 添加进灰名单",
                "message_type": "group",
                "group_id": gid,
                "user_id": admin,
            }
        ]
        assert fake_onebot.find("set_group_kick") == []
        assert read_json_file(path) == {"30001": [500]}

        # Second occurrence (other trigger prefix) kicks and removes the entry.
        fake_onebot.clear()
        await runtime.submit_event(group_event("添加灰名单 [CQ:at,qq=500]", uid=admin, gid=gid))
        assert fake_onebot.find("set_group_kick") == [{"group_id": gid, "user_id": 500}]
        assert fake_onebot.sent_messages()[-1]["message"] == "两次添加灰名单，踢出 Gray"
        assert fake_onebot.sent_messages()[-1]["message_type"] == "group"
        assert read_json_file(path) == {"30001": []}

        # Failed kick: private notice to the requester with a valid private meta.
        fake_onebot.clear()
        fake_onebot.fail_actions.add("set_group_kick")
        await runtime.submit_event(group_event("加入灰名单 [CQ:at,qq=501]", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "将 GrayTwo 添加进灰名单"
        assert read_json_file(path) == {"30001": [501]}
        await runtime.submit_event(group_event("加入灰名单 [CQ:at,qq=501]", uid=admin, gid=gid))
        assert fake_onebot.sent_messages()[-1] == {
            "message": "无法踢出\nmsg:",
            "message_type": "private",
            "user_id": admin,
        }
        assert read_json_file(path) == {"30001": []}
        fake_onebot.fail_actions.discard("set_group_kick")

        # Missing numeric target: refused, never stores/kicks user 0.
        fake_onebot.clear()
        await runtime.submit_event(group_event("加入灰名单", uid=admin, gid=gid))
        assert fake_onebot.sent_messages() == [
            {
                "message": GRAY_INVALID_TARGET,
                "message_type": "group",
                "group_id": gid,
                "user_id": admin,
            }
        ]
        assert fake_onebot.find("set_group_kick") == []
        assert read_json_file(path) == {"30001": []}
        await runtime.submit_event(group_event("加入灰名单 @everyone", uid=admin, gid=gid))
        assert fake_onebot.find("set_group_kick") == []
        assert read_json_file(path) == {"30001": []}

        # Private chats and non-prefix text are ignored.
        fake_onebot.clear()
        await runtime.submit_event(private_event("加入灰名单 501", uid=admin))
        await runtime.submit_event(group_event("不要加入灰名单 501", uid=admin, gid=gid))
        assert fake_onebot.sent_messages() == []
        assert fake_onebot.find("set_group_kick") == []

        # reload_state picks up external edits.
        write_json_file(path, {"30001": [501]})
        result = await runtime.manager.reload_state("op_gray")
        assert result.ok
        fake_onebot.clear()
        await runtime.submit_event(group_event("加入灰名单 501", uid=admin, gid=gid))
        assert fake_onebot.find("set_group_kick") == [{"group_id": gid, "user_id": 501}]
        assert last_message(fake_onebot, group_id=gid) == "两次添加灰名单，踢出 GrayTwo"
        assert read_json_file(path) == {"30001": []}

        # Corrupt reload fails and keeps the current in-memory state.
        await runtime.submit_event(group_event("加入灰名单 501", uid=admin, gid=gid))
        assert read_json_file(path) == {"30001": [501]}
        path.write_text("{broken", encoding="utf-8")
        result = await runtime.manager.reload_state("op_gray")
        assert not result.ok
        fake_onebot.clear()
        await runtime.submit_event(group_event("加入灰名单 501", uid=admin, gid=gid))
        assert fake_onebot.find("set_group_kick") == [{"group_id": gid, "user_id": 501}]
        assert read_json_file(path) == {"30001": []}
        assert (
            await runtime.manager.active["op_gray"].plugin.help(None)
            == "群灰名单：使用 加入灰名单 @xxx 使用"
        )
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- recall
class RecallOneBot(FakeOneBot):
    """FakeOneBot with ``get_msg`` returning stored message metadata."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: dict[int, dict[str, Any]] = {}

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        action = request.match_info["action"]
        if action != "get_msg":
            return await super()._handle(request)
        if request.method == "POST":
            try:
                payload = await request.json()
            except Exception:
                payload = None
        else:
            payload = dict(request.query)
        self.calls.append(
            {
                "method": request.method,
                "action": action,
                "payload": payload,
                "authorization": request.headers.get("Authorization"),
            }
        )
        message = None
        if isinstance(payload, dict):
            try:
                message = self.messages.get(int(payload.get("message_id", 0)))
            except (TypeError, ValueError):
                message = None
        if message is None:
            return web.json_response({"status": "failed", "retcode": 100, "data": None})
        return web.json_response({"status": "ok", "retcode": 0, "data": message})


@pytest.fixture
async def recall_onebot():
    server = RecallOneBot()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def test_recall_requires_ownership_or_privilege(recall_onebot, tmp_path):
    fake = recall_onebot
    gid, other_gid = 30001, 30002
    member, other, admin = 20001, 20002, 20003
    add_member(fake, gid, member, "member", "Member")
    add_member(fake, gid, other, "member", "Other")
    add_member(fake, gid, admin, "admin", "Admin")
    fake.messages = {
        555: {
            "message_id": 555,
            "message_type": "group",
            "group_id": gid,
            "sender": {"user_id": member},
        },
        556: {
            "message_id": 556,
            "message_type": "group",
            "group_id": gid,
            "sender": {"user_id": other},
        },
        558: {
            "message_id": 558,
            "message_type": "group",
            "group_id": other_gid,
            "sender": {"user_id": other},
        },
        -559: {
            "message_id": -559,
            "message_type": "group",
            "group_id": gid,
            "sender": {"user_id": member},
        },
    }
    runtime = await start_runtime(fake, tmp_path, ["recall"])
    try:
        # Own message: verified through get_msg, deleted, no reply.
        fake.clear()
        await runtime.submit_event(group_event("[CQ:reply,id=555]recall", uid=member, gid=gid))
        assert fake.find("get_msg") == [{"message_id": 555}]
        assert fake.find("delete_msg") == [{"message_id": 555}]
        assert fake.sent_messages() == []

        # Someone else's message as a plain member: refused.
        fake.clear()
        await runtime.submit_event(
            group_event("[CQ:reply,id=556] please recall", uid=member, gid=gid)
        )
        assert fake.find("get_msg", message_id=556)
        assert fake.find("delete_msg") == []
        reply = fake.sent_messages()[-1]
        assert reply["message_type"] == "group" and reply["group_id"] == gid
        assert reply["message"] == "你只能撤回自己的消息（群管理员或 OP 可撤回他人消息）"

        # Group admin may recall another member's message in the same group.
        fake.clear()
        await runtime.submit_event(group_event("[CQ:reply,id=556]recall", uid=admin, gid=gid))
        assert fake.find("delete_msg") == [{"message_id": 556}]
        assert fake.sent_messages() == []

        # Group admin may not recall a message that belongs to another group.
        fake.clear()
        await runtime.submit_event(group_event("[CQ:reply,id=558]recall", uid=admin, gid=gid))
        assert fake.find("delete_msg") == []
        assert (
            fake.sent_messages()[-1]["message"]
            == "你只能撤回自己的消息（群管理员或 OP 可撤回他人消息）"
        )

        # Bot OP may recall any verified message, even from private chat.
        fake.clear()
        await runtime.submit_event(private_event("[CQ:reply,id=558]recall", uid=OP))
        assert fake.find("delete_msg") == [{"message_id": 558}]
        assert fake.sent_messages() == []

        # Unknown target: cannot verify -> refuse even for an OP.
        fake.clear()
        await runtime.submit_event(group_event("[CQ:reply,id=999]recall", uid=OP, gid=gid))
        assert fake.find("get_msg", message_id=999)
        assert fake.find("delete_msg") == []
        assert fake.sent_messages()[-1]["message"] == "无法确认目标消息，撤回已拒绝"

        # Negative ids parse like C++ and can still be verified.
        fake.clear()
        await runtime.submit_event(group_event("[CQ:reply,id=-559]recall", uid=member, gid=gid))
        assert fake.find("delete_msg") == [{"message_id": -559}]

        # Malformed reply id: refuse without asking OneBot for garbage.
        fake.clear()
        await runtime.submit_event(group_event("[CQ:reply,id=]recall", uid=member, gid=gid))
        assert fake.find("get_msg") == []
        assert fake.find("delete_msg") == []
        assert fake.sent_messages()[-1]["message"] == "无法确认目标消息，撤回已拒绝"

        # Non-triggers: missing reply code, missing "recall", wrong case.
        fake.clear()
        await runtime.submit_event(group_event("[CQ:reply,id=555]删除", uid=member, gid=gid))
        await runtime.submit_event(group_event("recall", uid=member, gid=gid))
        await runtime.submit_event(group_event("[CQ:reply,id=555]RECALL", uid=member, gid=gid))
        assert fake.calls == []

        plugin = runtime.manager.active["recall"].plugin
        assert await plugin.help(None) == "撤回消息：回复某句话输入recall"
    finally:
        await runtime.stop()


async def test_recall_refuses_when_sender_cannot_be_verified(fake_onebot, tmp_path):
    gid = 30001
    add_member(fake_onebot, gid, 20003, "admin", "Admin")
    runtime = await start_runtime(fake_onebot, tmp_path, ["recall"])
    try:
        # Base FakeOneBot answers get_msg with data lacking a sender.
        fake_onebot.clear()
        await runtime.submit_event(group_event("[CQ:reply,id=42]recall", uid=20003, gid=gid))
        assert fake_onebot.find("get_msg", message_id=42)
        assert fake_onebot.find("delete_msg") == []
        assert fake_onebot.sent_messages()[-1]["message"] == "无法确认目标消息，撤回已拒绝"

        # Bot OP cannot bypass the failed verification either.
        fake_onebot.clear()
        await runtime.submit_event(private_event("[CQ:reply,id=42]recall", uid=OP))
        assert fake_onebot.find("delete_msg") == []
        assert fake_onebot.sent_messages()[-1]["message"] == "无法确认目标消息，撤回已拒绝"
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- informer
INFORM_HELP = (
    "inform.list 列出当前消息\n"
    "inform.add [wday-]hh[:mm] message "
    "加入一条提醒消息，其中hh,mm可为*或不填默认0\n"
    "inform.del id 删除"
)
INFORM_EMPTY_HINT = "请输入提醒内容。格式: inform.add [wday-]hh[:mm] message"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("12", (True, r"\d+(-)12:00:00")),
        ("12:30", (True, r"\d+(-)12:30:00")),
        ("09", (True, r"\d+(-)09:00:00")),
        ("12:", (True, r"\d+(-)12:00:00")),
        ("*", (True, r"\d+(-)\d+:00:00")),
        ("*:30", (True, r"\d+(-)\d+:30:00")),
        ("*:*", (True, r"\d+(-)\d+:\d+:00")),
        ("7-9", (True, r"0(-)09:00:00")),
        ("1-09:05", (True, r"1(-)09:05:00")),
        ("*-23:59", (True, r"\d+(-)23:59:00")),
        ("0-12:00", (False, "")),
        ("8-12:00", (False, "")),
        ("24:00", (False, "")),
        ("12:60", (False, "")),
        ("12:30:00", (False, "")),
        ("12::30", (False, "")),
        ("", (False, "")),
        ("-12", (False, "")),
        ("12-", (False, "")),
        ("xx:30", (False, "")),
    ],
)
def test_informer_time_pattern_to_regex(text: str, expected: tuple[bool, str]) -> None:
    assert parse_time_pattern(text) == expected


async def test_informer_commands_validation_and_reminders(fake_onebot, tmp_path):
    gid = 30001
    uid = 20001
    runtime = await start_runtime(fake_onebot, tmp_path, ["informer"])
    try:
        plugin = runtime.manager.active["informer"].plugin
        # Freeze the clock far away from any configured reminder.
        clock = {"now": datetime(2026, 12, 26, 11, 59, 30, tzinfo=TZ)}
        runtime.now = lambda: clock["now"]
        path = tmp_path / "data/plugins/informer/informer.json"
        group_key = (gid << 1) + 1
        private_key = uid << 1
        fake_onebot.clear()

        # Help text and add/validation.
        await runtime.submit_event(group_event("inform.help", uid=uid, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == INFORM_HELP
        await runtime.submit_event(group_event("inform.list", uid=uid, gid=gid))
        # An empty list produces an empty reply, which sends nothing.
        assert len(fake_onebot.find("send_msg", group_id=gid)) == 1

        await runtime.submit_event(group_event("inform.add 12:30 hello group", uid=uid, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "Added."
        assert read_json_file(path) == [
            {"id": group_key, "1": True, "2": r"\d+(-)12:30:00", "3": "hello group"}
        ]

        # Private reminders use a separate list/key.
        await runtime.submit_event(private_event("inform.add 7-09:05 weekend", uid=uid))
        assert last_message(fake_onebot, user_id=uid) == "Added."
        assert read_json_file(path) == [
            {"id": private_key, "1": True, "2": "0(-)09:05:00", "3": "weekend"},
            {
                "id": group_key,
                "1": True,
                "2": r"\d+(-)12:30:00",
                "3": "hello group",
            },
        ]

        fake_onebot.clear()
        await runtime.submit_event(group_event("inform.list", uid=uid, gid=gid))
        assert (
            last_message(fake_onebot, group_id=gid) == r"[0] Time: \d+(-)12:30:00 msg: hello group"
        )
        await runtime.submit_event(private_event("inform.list", uid=uid))
        assert last_message(fake_onebot, user_id=uid) == "[0] Time: 0(-)09:05:00 msg: weekend"

        # Invalid patterns / missing message / missing reminder content.
        for bad in (
            "inform.add 25:00 bad",
            "inform.add 12:60 bad",
            "inform.add 12:30:00 bad",
            "inform.add 8-12:00 bad",
            "inform.add 0-12:00 bad",
            "inform.add nope bad",
        ):
            await runtime.submit_event(group_event(bad, uid=uid, gid=gid))
            assert last_message(fake_onebot, group_id=gid) == "Invalid time pattern."
        await runtime.submit_event(group_event("inform.add 12:30", uid=uid, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == INFORM_EMPTY_HINT
        await runtime.submit_event(group_event("inform.add", uid=uid, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == INFORM_EMPTY_HINT

        # Second group reminder (wildcards).
        await runtime.submit_event(group_event("inform.add *:00 top of hour", uid=uid, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "Added."
        assert len(read_json_file(path)) == 3

        # Invalid ids must not crash or modify the list.
        for bad, expected in (
            ("inform.del 5", "Invalid id: 5"),
            ("inform.del 99999999999999999999999", "Invalid id: 99999999999999999999999"),
            ("inform.del 2", "Invalid id: 2"),
        ):
            await runtime.submit_event(group_event(bad, uid=uid, gid=gid))
            assert last_message(fake_onebot, group_id=gid) == expected
        assert len(read_json_file(path)) == 3

        # Delete index 0 -> the 12:30 reminder is removed and persisted.
        fake_onebot.clear()
        await runtime.submit_event(group_event("inform.del 0", uid=uid, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "Deleted id: 0"
        assert read_json_file(path) == [
            {"id": private_key, "1": True, "2": "0(-)09:05:00", "3": "weekend"},
            {
                "id": group_key,
                "1": True,
                "2": r"\d+(-)\d+:00:00",
                "3": "top of hour",
            },
        ]

        # Re-add a 12:30 reminder for the firing test.
        await runtime.submit_event(group_event("inform.add 12:30 hello group", uid=uid, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "Added."

        # Reminder fires at 12:30:00 local time in the group chat.
        fake_onebot.clear()
        clock["now"] = datetime(2026, 12, 26, 12, 30, 0, tzinfo=TZ)
        await wait_until(
            lambda: any(m["message"] == "hello group" for m in fake_onebot.sent_messages()),
            timeout=3.0,
        )
        assert fake_onebot.find("send_msg", message="hello group")[-1] == {
            "message": "hello group",
            "message_type": "group",
            "group_id": gid,
            "user_id": 0,
        }
        count = len(fake_onebot.find("send_msg", message="hello group"))
        assert count == 1
        # Still matching on later ticks: must not repeat within the same match window.
        await asyncio.sleep(0.7)
        assert len(fake_onebot.find("send_msg", message="hello group")) == 1

        # Time no longer matches -> re-armed; matches again -> second send.
        def all_informed() -> bool:
            return all(
                entry.informed for entries in plugin._reminders.values() for entry in entries
            )

        clock["now"] = datetime(2026, 12, 26, 12, 30, 1, tzinfo=TZ)
        await wait_until(all_informed, timeout=3.0)
        clock["now"] = datetime(2026, 12, 26, 12, 30, 0, tzinfo=TZ)
        await wait_until(
            lambda: len(fake_onebot.find("send_msg", message="hello group")) == 2,
            timeout=3.0,
        )

        # Private weekday reminder (Sunday 09:05) fires only on Sunday (tm_wday 0).
        fake_onebot.clear()
        clock["now"] = datetime(2026, 12, 28, 9, 5, 0, tzinfo=TZ)  # Monday
        await plugin._check_inform()
        assert fake_onebot.find("send_msg", message="weekend") == []
        clock["now"] = datetime(2026, 12, 27, 9, 5, 0, tzinfo=TZ)  # Sunday
        await wait_until(lambda: bool(fake_onebot.find("send_msg", message="weekend")), timeout=3.0)
        assert fake_onebot.find("send_msg", message="weekend")[-1] == {
            "message": "weekend",
            "message_type": "private",
            "user_id": uid,
        }

        # reload_state picks up external edits.
        write_json_file(
            path,
            [
                {
                    "id": group_key,
                    "1": True,
                    "2": r"\d+(-)08:00:00",
                    "3": "after reload",
                }
            ],
        )
        result = await runtime.manager.reload_state("informer")
        assert result.ok
        fake_onebot.clear()
        clock["now"] = datetime(2026, 12, 26, 8, 0, 0, tzinfo=TZ)
        await wait_until(
            lambda: bool(fake_onebot.find("send_msg", message="after reload")), timeout=3.0
        )
        assert fake_onebot.find("send_msg", message="after reload")[-1]["group_id"] == gid

        # Corrupt state: reload fails and the previous reminders keep working.
        clock["now"] = datetime(2026, 12, 26, 8, 0, 1, tzinfo=TZ)
        await wait_until(all_informed, timeout=3.0)
        path.write_text("{not json", encoding="utf-8")
        result = await runtime.manager.reload_state("informer")
        assert not result.ok
        assert "重载 informer 配置失败" in result.message
        fake_onebot.clear()
        clock["now"] = datetime(2026, 12, 26, 8, 0, 0, tzinfo=TZ)
        await wait_until(
            lambda: len(fake_onebot.find("send_msg", message="after reload")) == 1,
            timeout=3.0,
        )

        assert await plugin.help(None) == "定时提醒。详情 inform.help"
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- memberchangef
WELCOME_HELP = (
    "入群欢迎词帮助\n"
    "welcome.help\n"
    "设置入群消息 [后接入群提示消息，{{username}}代表用户名]\n"
    "删除入群消息"
)


async def test_memberchangef_permissions_templates_and_debounce(fake_onebot, tmp_path):
    gid, gid2 = 30001, 30002
    admin, member, joiner, joiner2, joiner3 = 20003, 20001, 500, 501, 502
    add_member(fake_onebot, gid, admin, "admin", "Admin", card="AdminCard")
    add_member(fake_onebot, gid, member, "member", "Member")
    add_member(fake_onebot, gid, joiner, "member", "Newbie")
    add_member(fake_onebot, gid, joiner2, "member", "Second")
    add_member(fake_onebot, gid2, joiner3, "member", "DefaultUser")
    runtime = await start_runtime(fake_onebot, tmp_path, ["memberchangef"])
    try:
        active = runtime.manager.active["memberchangef"]
        plugin = active.plugin
        # Freeze the debounce clock. No pending join exists yet, so the
        # background 500 ms tick is harmless while this clock is installed.
        clock = {"now": 1000.0}
        plugin._monotonic = lambda: clock["now"]

        cfg = tmp_path / "config/plugins/memberchangef/welcome_messages.json"
        assert read_json_file(cfg) == {"default": ""}
        fake_onebot.clear()

        # Manager permission checks (group admin or bot OP only).
        await runtime.submit_event(group_event("welcome.help", uid=member, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "入群欢迎词为管理员功能"
        await runtime.submit_event(group_event("设置入群消息 坏人消息", uid=member, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "你没有权限设置入群消息"
        assert "30001" not in read_json_file(cfg)
        await runtime.submit_event(group_event("hello", uid=member, gid=gid))
        assert fake_onebot.find("send_msg", group_id=gid)[-1]["message"] == "你没有权限设置入群消息"

        # Admin help and template setting (preview formatted with setter name).
        await runtime.submit_event(group_event("welcome.help", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == WELCOME_HELP
        await runtime.submit_event(
            group_event("设置入群消息 欢迎 {{username}} 入群", uid=admin, gid=gid)
        )
        assert last_message(fake_onebot, group_id=gid) == "设置入群消息成功!\n欢迎 AdminCard 入群"
        assert read_json_file(cfg) == {"30001": "欢迎 {{username}} 入群", "default": ""}

        # Internal 1000 joins are debounced: nothing is sent before 5 s.
        injected: list[dict[str, Any]] = []
        original_inject = runtime.bot.inject_message

        async def spy(payload: dict[str, Any]) -> None:
            injected.append(payload)
            await original_inject(payload)

        runtime.bot.inject_message = spy  # type: ignore[method-assign]
        fake_onebot.clear()
        clock["now"] = 1002.0
        await runtime.submit_event(
            make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", gid, joiner)
        )
        assert fake_onebot.sent_messages() == []
        clock["now"] = 1006.9
        await plugin._flush_welcome_queue()
        assert fake_onebot.sent_messages() == []
        assert injected == []

        # A second join at 1006.9 extends the deadline to 1011.9 but keeps the
        # first payload (member 500, "欢迎 Newbie 入群").
        await runtime.submit_event(
            make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", gid, joiner2)
        )
        clock["now"] = 1011.8
        await plugin._flush_welcome_queue()
        assert fake_onebot.sent_messages() == []
        assert injected == []

        clock["now"] = 1011.9
        await plugin._flush_welcome_queue()
        assert fake_onebot.sent_messages() == [
            {
                "message": "欢迎 Newbie 入群",
                "message_type": "group",
                "group_id": gid,
                "user_id": joiner,
            }
        ]
        assert injected == [
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": gid,
                "user_id": joiner,
                "message": "$m_welcome",
                "raw_message": "$m_welcome",
                "font": 0,
                "sender": {"user_id": joiner},
            }
        ]
        # The synthetic message really went through the pipeline without errors.
        await asyncio.sleep(0.6)
        assert len(fake_onebot.sent_messages()) == 1
        assert len(injected) == 1
        await plugin._flush_welcome_queue()
        assert len(fake_onebot.sent_messages()) == 1

        # A later join gets a fresh timer and the second member's welcome.
        clock["now"] = 1020.0
        await runtime.submit_event(
            make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", gid, joiner2)
        )
        clock["now"] = 1024.99
        await plugin._flush_welcome_queue()
        assert len(fake_onebot.sent_messages()) == 1
        clock["now"] = 1025.0
        await plugin._flush_welcome_queue()
        assert len(fake_onebot.sent_messages()) == 2
        assert fake_onebot.sent_messages()[-1] == {
            "message": "欢迎 Second 入群",
            "message_type": "group",
            "group_id": gid,
            "user_id": joiner2,
        }
        assert len(injected) == 2 and injected[-1]["user_id"] == joiner2

        # Deleting the group template suppresses welcome texts (empty overrides default).
        fake_onebot.clear()
        await runtime.submit_event(group_event("删除入群消息", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "删除入群消息成功"
        assert read_json_file(cfg) == {"30001": "", "default": ""}
        fake_onebot.clear()
        await runtime.submit_event(
            make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", gid, joiner)
        )
        clock["now"] = 2000.0
        await plugin._flush_welcome_queue()
        assert fake_onebot.sent_messages() == []
        assert len(injected) == 2

        # Default template is used by groups without a specific entry.
        raw = read_json_file(cfg)
        raw["default"] = "默认欢迎 {{username}}"
        write_json_file(cfg, raw)
        result = await runtime.manager.reload_state("memberchangef")
        assert result.ok
        fake_onebot.clear()
        clock["now"] = 3000.0
        await runtime.submit_event(
            make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", gid2, joiner3)
        )
        clock["now"] = 3005.0
        await plugin._flush_welcome_queue()
        assert fake_onebot.sent_messages() == [
            {
                "message": "默认欢迎 DefaultUser",
                "message_type": "group",
                "group_id": gid2,
                "user_id": joiner3,
            }
        ]
        assert injected[-1]["group_id"] == gid2 and injected[-1]["user_id"] == joiner3

        # Bot OP who is not a member of the group can still set a template.
        fake_onebot.clear()
        await runtime.submit_event(group_event("设置入群消息 OP模板", uid=OP, gid=gid2))
        assert last_message(fake_onebot, group_id=gid2) == "设置入群消息成功!\nOP模板"
        saved = read_json_file(cfg)
        assert saved["30002"] == "OP模板"
        assert saved["default"] == "默认欢迎 {{username}}"

        # Non-trigger messages / private commands / other internal ids are ignored.
        fake_onebot.clear()
        await runtime.submit_event(private_event("设置入群消息 x", uid=admin))
        await runtime.submit_event(group_event("welcome.help!", uid=admin, gid=gid))
        await runtime.submit_event(make_internal_message(1001, "flag", gid, joiner))
        await runtime.submit_event(group_event("welcome.help", uid=admin, gid=0))
        clock["now"] = 4000.0
        await plugin._flush_welcome_queue()
        assert fake_onebot.calls == []
        assert len(injected) == 3

        # Help visibility.
        assert (
            await plugin.help(MsgMeta("group", admin, gid, 0), HelpLevel.GROUP_ADMIN)
            == "入群欢迎词管理（管理员）。帮助：welcome.help"
        )
        assert (
            await plugin.help(MsgMeta("private", OP, 0, 0), HelpLevel.BOT_ADMIN)
            == "入群欢迎词管理（管理员）。帮助：welcome.help"
        )
        assert await plugin.help(MsgMeta("group", member, gid, 0), HelpLevel.PUBLIC_ONLY) == ""
        assert await plugin.help(None) == ""
    finally:
        await runtime.stop()


# --------------------------------------------------------------------------- birthday
BIRTHDAY_PUBLIC_HELP = "日期提醒帮助\ndate.help\ndate.add MMDD event\ndate.list\ndate.send"
BIRTHDAY_ADMIN_HELP = (
    BIRTHDAY_PUBLIC_HELP
    + "\n"
    + "date.del event\n"
    + "date.inf.add days\n"
    + "date.inf.del days\n"
    + "date.inf.list"
)


def test_birthday_date_between_handles_year_rollover_and_leap_years() -> None:
    assert date_between((12, 26), (12, 26), 2026) == 0
    assert date_between((12, 31), (1, 1), 2026) == 1
    assert date_between((12, 26), (1, 1), 2026) == 6
    assert date_between((12, 26), (12, 30), 2026) == 4
    assert date_between((12, 26), (12, 25), 2026) == 364
    assert date_between((12, 26), (12, 25), 2027) == 365
    assert date_between((12, 26), (2, 28), 2026) == 64
    assert date_between((12, 26), (2, 29), 2027) == 65
    assert date_between((1, 1), (3, 1), 2026) == 59
    assert date_between((1, 1), (3, 1), 2028) == 60


async def test_birthday_commands_reports_midnight_timer_and_reload(fake_onebot, tmp_path):
    gid, gid2, gid3 = 30001, 30002, 30003
    admin, member, admin3 = 20003, 20001, 20004
    add_member(fake_onebot, gid, admin, "admin", "Admin")
    add_member(fake_onebot, gid, member, "member", "Member")
    add_member(fake_onebot, gid3, admin3, "admin", "Admin3")
    cfg = tmp_path / "config/plugins/birthday/birthday.json"
    write_json_file(
        cfg,
        {
            "30001": [
                {"who": "NewYear", "mm": 1, "dd": 1},
                {"who": "Past", "mm": 12, "dd": 25},
                {"who": "TodayKid", "mm": 12, "dd": 26},
                {"who": "Near", "mm": 12, "dd": 27},
                {"who": "Soon", "mm": 12, "dd": 28},
            ],
            "30002": [{"who": "OtherToday", "mm": 12, "dd": 26}],
            "0": [1, 2, 6, 364],
        },
    )
    runtime = await start_runtime(fake_onebot, tmp_path, ["birthday"])
    try:
        plugin = runtime.manager.active["birthday"].plugin
        clock = {"now": datetime(2026, 12, 26, 12, 0, 0, tzinfo=TZ)}
        runtime.now = lambda: clock["now"]
        fake_onebot.clear()

        # Triggers: only group messages starting with "date." are handled.
        await runtime.submit_event(private_event("date.help", uid=admin))
        await runtime.submit_event(group_event("hello", uid=member, gid=gid))
        assert fake_onebot.calls == []

        # Help text depends on manager permission (bot OP or group admin).
        await runtime.submit_event(group_event("date.help", uid=member, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == BIRTHDAY_PUBLIC_HELP
        await runtime.submit_event(group_event("date.help", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == BIRTHDAY_ADMIN_HELP
        # A bot OP without a group role still counts as manager.
        await runtime.submit_event(group_event("date.help", uid=OP, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == BIRTHDAY_ADMIN_HELP

        # date.list / date.send in a group (public command).
        await runtime.submit_event(group_event("date.list", uid=member, gid=gid))
        assert (
            last_message(fake_onebot, group_id=gid)
            == "NewYear: 0101\nPast: 1225\nTodayKid: 1226\nNear: 1227\nSoon: 1228"
        )
        await runtime.submit_event(group_event("date.list", uid=member, gid=29999))
        assert last_message(fake_onebot, group_id=29999) == "空空的"

        fake_onebot.clear()
        await runtime.submit_event(group_event("date.send", uid=member, gid=gid))
        assert fake_onebot.sent_messages() == [
            {
                "message": "今天的特殊日子！\nTodayKid！",
                "message_type": "group",
                "group_id": gid,
                "user_id": 0,
            },
            {
                "message": (
                    "接下来的日子：\n"
                    "Near: 1227 还有 1 天！\n"
                    "Soon: 1228 还有 2 天！\n"
                    "NewYear: 0101 还有 6 天！\n"
                    "Past: 1225 还有 364 天！"
                ),
                "message_type": "group",
                "group_id": gid,
                "user_id": 0,
            },
        ]
        # date.send for another group never leaks into groups 30001/30002.
        fake_onebot.clear()
        await runtime.submit_event(group_event("date.send", uid=member, gid=gid3))
        assert fake_onebot.sent_messages() == []

        # date.add validation and insertion order.
        await runtime.submit_event(group_event("date.add 0229 LeapDay", uid=member, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "加入 LeapDay 的日期 0229"
        await runtime.submit_event(group_event("date.add 1301 BadMonth", uid=member, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "1301 不是一个有效日期！"
        await runtime.submit_event(group_event("date.add 0230 BadFeb", uid=member, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "0230 不是一个有效日期！"
        await runtime.submit_event(group_event("date.add 0000 ZeroDay", uid=member, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "0000 不是一个有效日期！"
        await runtime.submit_event(group_event("date.add abcd Who", uid=member, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "abcd 日期不是数字"
        await runtime.submit_event(group_event("date.add 123 Ally", uid=member, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "123 请使用 MMDD 日期格式"
        await runtime.submit_event(group_event("date.add 0101", uid=member, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "0101 请输入事件描述"
        await runtime.submit_event(
            group_event("date.add 1225 Christmas Carol", uid=member, gid=gid3)
        )
        assert last_message(fake_onebot, group_id=gid3) == "加入 Christmas Carol 的日期 1225"
        await runtime.submit_event(group_event("date.add 0101 New Year", uid=member, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "加入 New Year 的日期 0101"
        await runtime.submit_event(group_event("date.list", uid=member, gid=gid3))
        assert (
            last_message(fake_onebot, group_id=gid3)
            == "New Year: 0101\nLeapDay: 0229\nChristmas Carol: 1225"
        )
        saved = read_json_file(cfg)
        assert saved["30003"] == [
            {"mm": 1, "dd": 1, "who": "New Year"},
            {"mm": 2, "dd": 29, "who": "LeapDay"},
            {"mm": 12, "dd": 25, "who": "Christmas Carol"},
        ]
        # date.add without any arguments sends nothing (original empty reply).
        fake_onebot.clear()
        await runtime.submit_event(group_event("date.add", uid=member, gid=gid3))
        assert fake_onebot.sent_messages() == []

        # Admin-only commands.
        for command in (
            "date.del LeapDay",
            "date.inf.add 3",
            "date.inf.del 3",
        ):
            await runtime.submit_event(group_event(command, uid=member, gid=gid3))
            assert last_message(fake_onebot, group_id=gid3) == "只有管理员可以哦"
        await runtime.submit_event(group_event("date.del Nobody", uid=admin3, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "找不到 Nobody 的日期"
        await runtime.submit_event(group_event("date.del LeapDay", uid=admin3, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "删除了 LeapDay 的日期"
        assert [b["who"] for b in read_json_file(cfg)["30003"]] == [
            "New Year",
            "Christmas Carol",
        ]
        # date.del without a name removes entries with an empty name (none here).
        await runtime.submit_event(group_event("date.del", uid=admin3, gid=gid3))
        assert last_message(fake_onebot, group_id=gid3) == "找不到  的日期"

        # Reminder intervals: public list, admin add/del, persisted sorted.
        await runtime.submit_event(group_event("date.inf.list", uid=member, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "提示时长为 1, 2, 6, 364 天"
        await runtime.submit_event(group_event("date.inf.add 3", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "提示时长加入 3 天"
        await runtime.submit_event(group_event("date.inf.add 7", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "提示时长加入 7 天"
        await runtime.submit_event(group_event("date.inf.list", uid=member, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "提示时长为 1, 2, 3, 6, 7, 364 天"
        await runtime.submit_event(group_event("date.inf.del 3", uid=admin, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "提示时长删除 3 天"
        assert read_json_file(cfg)["0"] == [1, 2, 6, 7, 364]

        # Unknown date.* command (still handled because of the prefix).
        await runtime.submit_event(group_event("date.unknown", uid=member, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "未知命令，请使用 date.help 查看帮助"

        # ---- midnight timer -------------------------------------------------
        # Fresh instance: has_sent is True, so entering 00:xx does not send.
        plugin._has_sent = True
        fake_onebot.clear()
        clock["now"] = datetime(2026, 12, 27, 0, 0, 1, tzinfo=TZ)
        await plugin._check_date()
        await asyncio.sleep(0.6)
        assert fake_onebot.sent_messages() == []

        # Any non-midnight tick re-arms the report.
        clock["now"] = datetime(2026, 12, 26, 23, 59, 0, tzinfo=TZ)
        await plugin._check_date()
        assert plugin._has_sent is False

        # First midnight tick sends today/upcoming reports to every group.
        fake_onebot.clear()
        clock["now"] = datetime(2026, 12, 27, 0, 0, 1, tzinfo=TZ)
        await plugin._check_date()
        await asyncio.sleep(0.6)
        assert fake_onebot.sent_messages() == [
            {
                "message": "今天的特殊日子！\nNear！",
                "message_type": "group",
                "group_id": gid,
                "user_id": 0,
            },
            {
                "message": ("接下来的日子：\nSoon: 1228 还有 1 天！\nTodayKid: 1226 还有 364 天！"),
                "message_type": "group",
                "group_id": gid,
                "user_id": 0,
            },
            {
                "message": "接下来的日子：\nOtherToday: 1226 还有 364 天！",
                "message_type": "group",
                "group_id": gid2,
                "user_id": 0,
            },
        ]

        # Later ticks in the same midnight hour do not repeat the report.
        clock["now"] = datetime(2026, 12, 27, 0, 30, 0, tzinfo=TZ)
        await plugin._check_date()
        await asyncio.sleep(0.6)
        assert len(fake_onebot.sent_messages()) == 3

        # Leaving the midnight hour re-arms for the next night.
        clock["now"] = datetime(2026, 12, 27, 1, 0, 0, tzinfo=TZ)
        await plugin._check_date()
        assert plugin._has_sent is False
        fake_onebot.clear()
        clock["now"] = datetime(2026, 12, 27, 0, 0, 5, tzinfo=TZ)
        await plugin._check_date()
        await asyncio.sleep(0.6)
        assert len(fake_onebot.sent_messages()) == 3

        # reload_state picks up external edits; corrupt reload keeps old state.
        raw = read_json_file(cfg)
        raw["30001"] = [{"who": "Reloaded", "mm": 3, "dd": 3}]
        write_json_file(cfg, raw)
        result = await runtime.manager.reload_state("birthday")
        assert result.ok
        fake_onebot.clear()
        await runtime.submit_event(group_event("date.list", uid=member, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "Reloaded: 0303"
        cfg.write_text("{broken", encoding="utf-8")
        result = await runtime.manager.reload_state("birthday")
        assert not result.ok
        assert "重载 birthday 配置失败" in result.message
        fake_onebot.clear()
        await runtime.submit_event(group_event("date.list", uid=member, gid=gid))
        assert last_message(fake_onebot, group_id=gid) == "Reloaded: 0303"

        # Help visibility: admin description only for group admins in a group.
        assert (
            await plugin.help(MsgMeta("group", admin, gid, 0), HelpLevel.GROUP_ADMIN)
            == "日期提醒（管理员可配置删除与提醒周期）。帮助：date.help"
        )
        assert (
            await plugin.help(MsgMeta("group", member, gid, 0), HelpLevel.GROUP_ADMIN)
            == "日期提醒：记录群事件并定期提醒。帮助：date.help"
        )
        assert (
            await plugin.help(MsgMeta("private", OP, 0, 0), HelpLevel.BOT_ADMIN)
            == "日期提醒：记录群事件并定期提醒。帮助：date.help"
        )
        assert await plugin.help(None) == "日期提醒：记录群事件并定期提醒。帮助：date.help"
    finally:
        await runtime.stop()
