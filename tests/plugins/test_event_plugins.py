"""Tests for the default event plugins and the nativeQuery function plugin.

Most cases drive the plugins through a small fake context (no network, no
runtime) so event filtering, configuration, cooldowns and formatting are
checked deterministically.  A few integration tests use ``BotRuntime`` with
the ``fake_onebot`` fixture to verify dispatch and the internal-message flow.
"""

from __future__ import annotations

import importlib
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.config import AppConfig
from shinxbot.cq import cq_decode, cq_encode, trim
from shinxbot.errors import OneBotError
from shinxbot.internal import InternalType, make_internal_message
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime

OP = 10001
OTHER = 20002
BOT_QQ = 10000
GROUP = 30001


# ---------------------------------------------------------------------------
# Fake context / bot
# ---------------------------------------------------------------------------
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

    def messages(self, level: str) -> list[str]:
        return [text for kind, text in self.records if kind == level]


class FakeBot:
    def __init__(self, qq: int = BOT_QQ, operators: tuple[int, ...] = (OP,)) -> None:
        self.qq = qq
        self.operators = set(operators)
        self.calls: list[tuple[str, Any]] = []
        self.sent: list[tuple[str, MsgMeta]] = []
        self.injected: list[dict[str, Any]] = []
        self.username_requests: list[tuple[int, int]] = []
        self.order: list[tuple[str, str]] = []
        self.call_handler: Any = None
        self.send_error: Exception | None = None
        self.username_error: Exception | None = None
        self.username = "测试用户"

    def is_op(self, user_id: int) -> bool:
        return int(user_id) in self.operators

    async def call(self, action: str, payload: Any = None) -> Any:
        self.calls.append((action, payload))
        self.order.append(("call", action))
        if self.call_handler is not None:
            result = self.call_handler(action, payload)
            if inspect.isawaitable(result):
                result = await result
            return result
        return {"status": "ok", "retcode": 0, "data": {"message_id": 1}}

    async def send(self, text: str, meta: MsgMeta) -> Any:
        if self.send_error is not None:
            raise self.send_error
        trimmed = trim(text)
        if not trimmed:
            return {"data": {"message_id": 0}}
        self.sent.append((trimmed, meta))
        self.order.append(("send", trimmed))
        return {"status": "ok", "retcode": 0, "data": {"message_id": 1}}

    async def inject_message(self, payload: dict[str, Any]) -> None:
        self.injected.append(payload)
        self.order.append(("inject", str(payload.get("message_id"))))

    async def get_username(self, user_id: int, group_id: int) -> str:
        self.username_requests.append((user_id, group_id))
        if self.username_error is not None:
            raise self.username_error
        return self.username


class FakeCtx:
    def __init__(self, root: Path, bot: FakeBot) -> None:
        self.root = root
        self.bot = bot
        self.logger = FakeLogger()
        self.config_dir = root / "config" / "plugins" / "test"
        self.data_dir = root / "data" / "plugins" / "test"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def load_config(self, default: Any, filename: str = "config.json") -> Any:
        path = self.config_dir / filename
        if not path.exists():
            payload = json.loads(json.dumps(default))
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            return payload
        return json.loads(path.read_text(encoding="utf-8"))


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_ctx(root: Path, **bot_kwargs: Any) -> FakeCtx:
    return FakeCtx(root, FakeBot(**bot_kwargs))


def plugin_module(name: str) -> Any:
    return importlib.import_module(f"shinxbot_plugins.{name}")


async def load_plugin(name: str, ctx: Any) -> Plugin:
    module = plugin_module(name)
    plugin = module.PLUGIN(ctx)
    await plugin.setup()
    return plugin


def make_message(
    text: str,
    *,
    user_id: int = OP,
    message_type: str = "private",
    group_id: int = 0,
    message_id: int = 1,
) -> tuple[Message, MsgMeta]:
    meta = MsgMeta(message_type, user_id, group_id, message_id)
    return Message(text=text, meta=meta, raw={"message": text}), meta


def poke_event(
    *,
    group_id: int = GROUP,
    user_id: int = OTHER,
    target_id: int = BOT_QQ,
) -> dict[str, Any]:
    return {
        "post_type": "notice",
        "notice_type": "notify",
        "sub_type": "poke",
        "group_id": group_id,
        "user_id": user_id,
        "target_id": target_id,
    }


# ---------------------------------------------------------------------------
# Exports / metadata
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["friendadd", "groupinvite", "memberchange", "poke", "talkative"])
def test_event_plugin_exports(name: str) -> None:
    module = plugin_module(name)
    assert issubclass(module.PLUGIN, Plugin)
    assert module.PLUGIN.name == name
    assert module.PLUGIN.kind == "event"
    assert module.PLUGIN.description


def test_native_query_export() -> None:
    module = plugin_module("nativeQuery")
    assert issubclass(module.PLUGIN, Plugin)
    assert module.PLUGIN.name == "nativeQuery"
    assert module.PLUGIN.kind == "function"
    assert module.PLUGIN.description


# ---------------------------------------------------------------------------
# friendadd
# ---------------------------------------------------------------------------
async def test_friendadd_injects_friend_request_for_auto_approve(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("friendadd", ctx)

    await plugin.on_event(
        {
            "post_type": "request",
            "request_type": "friend",
            "user_id": OTHER,
            "flag": "flag-friend",
            "comment": "hello",
        }
    )

    assert ctx.bot.injected == [
        make_internal_message(InternalType.APPROVE_FRIEND_REQUEST, "flag-friend", 0, OTHER)
    ]
    payload = ctx.bot.injected[0]
    assert payload == {
        "post_type": "message",
        "message_type": "internal",
        "message": "flag-friend",
        "message_id": 1001,
        "group_id": 0,
        "user_id": OTHER,
    }
    assert ctx.bot.calls == []
    assert ctx.bot.sent == []


async def test_friendadd_missing_flag_is_ignored(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("friendadd", ctx)
    await plugin.on_event({"post_type": "request", "request_type": "friend", "user_id": OTHER})
    assert ctx.bot.injected == []
    assert ctx.bot.calls == []


async def test_friendadd_missing_user_id_defaults_to_zero(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("friendadd", ctx)
    await plugin.on_event({"post_type": "request", "request_type": "friend", "flag": "only-flag"})
    assert ctx.bot.injected == [
        make_internal_message(InternalType.APPROVE_FRIEND_REQUEST, "only-flag", 0, 0)
    ]


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"post_type": "request", "request_type": "group", "sub_type": "invite", "flag": "x"},
        {"post_type": "request", "flag": "x"},
        {"request_type": "friend", "flag": "x"},
        {"post_type": "message", "request_type": "friend", "flag": "x"},
        {"post_type": "notice", "notice_type": "friend_add", "user_id": OTHER, "flag": "x"},
    ],
)
async def test_friendadd_ignores_nonmatching_events(tmp_path: Path, event: dict[str, Any]) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("friendadd", ctx)
    await plugin.on_event(event)
    assert ctx.bot.injected == []
    assert ctx.bot.calls == []
    assert ctx.bot.sent == []


# ---------------------------------------------------------------------------
# groupinvite
# ---------------------------------------------------------------------------
async def test_groupinvite_injects_group_invite_for_auto_approve(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("groupinvite", ctx)

    await plugin.on_event(
        {
            "post_type": "request",
            "request_type": "group",
            "sub_type": "invite",
            "group_id": GROUP,
            "user_id": OTHER,
            "flag": "flag-invite",
            "comment": "join us",
        }
    )

    assert ctx.bot.injected == [
        make_internal_message(InternalType.APPROVE_GROUP_INVITE, "flag-invite", GROUP, OTHER)
    ]
    assert ctx.bot.injected[0]["message_id"] == 1002
    assert ctx.bot.injected[0]["message_type"] == "internal"
    assert ctx.bot.calls == []
    assert ctx.bot.sent == []


@pytest.mark.parametrize(
    "event",
    [
        {"post_type": "request", "request_type": "group", "sub_type": "invite", "group_id": GROUP},
        {"post_type": "request", "request_type": "group", "sub_type": "add", "flag": "x"},
        {"post_type": "request", "request_type": "friend", "sub_type": "invite", "flag": "x"},
        {"post_type": "request", "request_type": "group", "flag": "x"},
        {"request_type": "group", "sub_type": "invite", "flag": "x"},
        {"post_type": "notice", "request_type": "group", "sub_type": "invite", "flag": "x"},
    ],
)
async def test_groupinvite_ignores_nonmatching_events(
    tmp_path: Path, event: dict[str, Any]
) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("groupinvite", ctx)
    await plugin.on_event(event)
    assert ctx.bot.injected == []
    assert ctx.bot.calls == []
    assert ctx.bot.sent == []


async def test_groupinvite_missing_ids_default_to_zero(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("groupinvite", ctx)
    await plugin.on_event(
        {"post_type": "request", "request_type": "group", "sub_type": "invite", "flag": "f"}
    )
    assert ctx.bot.injected == [make_internal_message(InternalType.APPROVE_GROUP_INVITE, "f", 0, 0)]


# ---------------------------------------------------------------------------
# memberchange
# ---------------------------------------------------------------------------
async def test_memberchange_increase_queries_username_and_injects_welcome(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("memberchange", ctx)

    await plugin.on_event(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "group_id": GROUP,
            "user_id": OTHER,
            "operator_id": OP,
        }
    )

    assert ctx.bot.username_requests == [(OTHER, GROUP)]
    assert ctx.bot.injected == [
        make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", GROUP, OTHER)
    ]
    assert ctx.bot.injected[0]["message"] == ""
    assert ctx.bot.injected[0]["message_id"] == 1000
    assert ctx.bot.calls == []
    assert ctx.bot.sent == []
    assert f"member increase in group {GROUP} by {OTHER}" in ctx.logger.messages("info")


async def test_memberchange_decrease_only_logs(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("memberchange", ctx)

    await plugin.on_event(
        {
            "post_type": "notice",
            "notice_type": "group_decrease",
            "group_id": GROUP,
            "user_id": OTHER,
            "operator_id": 88888,
        }
    )

    assert ctx.bot.username_requests == [(OTHER, GROUP)]
    assert ctx.bot.injected == []
    assert ctx.bot.calls == []
    assert ctx.bot.sent == []
    assert f"member decrease in group {GROUP} by {OTHER} op 88888" in ctx.logger.messages("info")


async def test_memberchange_decrease_missing_operator_defaults_to_zero(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("memberchange", ctx)
    await plugin.on_event(
        {
            "post_type": "notice",
            "notice_type": "group_decrease",
            "group_id": GROUP,
            "user_id": OTHER,
        }
    )
    assert f"member decrease in group {GROUP} by {OTHER} op 0" in ctx.logger.messages("info")


async def test_memberchange_accepts_string_ids(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("memberchange", ctx)
    await plugin.on_event(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "group_id": str(GROUP),
            "user_id": str(OTHER),
        }
    )
    assert ctx.bot.username_requests == [(OTHER, GROUP)]
    assert ctx.bot.injected == [
        make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", GROUP, OTHER)
    ]


@pytest.mark.parametrize(
    ("event", "expected_group", "expected_user"),
    [
        (
            {"post_type": "notice", "notice_type": "group_increase", "user_id": OTHER},
            0,
            OTHER,
        ),
        (
            {"post_type": "notice", "notice_type": "group_increase", "group_id": GROUP},
            GROUP,
            0,
        ),
        (
            {"post_type": "notice", "notice_type": "group_increase"},
            0,
            0,
        ),
        (
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": "not-a-number",
                "user_id": None,
            },
            0,
            0,
        ),
    ],
)
async def test_memberchange_missing_or_invalid_ids_do_not_crash(
    tmp_path: Path, event: dict[str, Any], expected_group: int, expected_user: int
) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("memberchange", ctx)

    await plugin.on_event(event)  # must not raise

    assert ctx.bot.username_requests == []
    assert ctx.bot.injected == [
        make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", expected_group, expected_user)
    ]


async def test_memberchange_missing_ids_on_decrease_only_logs(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("memberchange", ctx)
    await plugin.on_event({"post_type": "notice", "notice_type": "group_decrease"})
    assert ctx.bot.username_requests == []
    assert ctx.bot.injected == []
    assert "member decrease in group 0 by 0 op 0" in ctx.logger.messages("info")


async def test_memberchange_username_lookup_failure_still_welcomes(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    ctx.bot.username_error = RuntimeError("lookup unavailable")
    plugin = await load_plugin("memberchange", ctx)

    await plugin.on_event(
        {
            "post_type": "notice",
            "notice_type": "group_increase",
            "group_id": GROUP,
            "user_id": OTHER,
        }
    )

    assert ctx.bot.username_requests == [(OTHER, GROUP)]
    assert ctx.bot.injected == [
        make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", GROUP, OTHER)
    ]
    warns = ctx.logger.messages("warning")
    assert any("lookup unavailable" in text for text in warns)
    assert f"member increase in group {GROUP} by {OTHER}" in ctx.logger.messages("info")


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"post_type": "notice", "notice_type": "group_ban", "group_id": GROUP, "user_id": OTHER},
        {"post_type": "notice", "notice_type": "friend_add", "user_id": OTHER},
        {
            "post_type": "message",
            "notice_type": "group_increase",
            "group_id": GROUP,
            "user_id": OTHER,
        },
        {"notice_type": "group_increase", "group_id": GROUP, "user_id": OTHER},
        {
            "post_type": "request",
            "notice_type": "group_decrease",
            "group_id": GROUP,
            "user_id": OTHER,
        },
    ],
)
async def test_memberchange_ignores_nonmatching_events(
    tmp_path: Path, event: dict[str, Any]
) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("memberchange", ctx)
    await plugin.on_event(event)
    assert ctx.bot.username_requests == []
    assert ctx.bot.injected == []
    assert ctx.bot.calls == []
    assert ctx.bot.sent == []
    assert ctx.logger.records == []


# ---------------------------------------------------------------------------
# talkative
# ---------------------------------------------------------------------------
async def test_talkative_sends_at_message_with_zero_user_and_message_id(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("talkative", ctx)

    await plugin.on_event(
        {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "honor",
            "honor_type": "talkative",
            "group_id": GROUP,
            "user_id": OTHER,
            "target_id": OTHER,
        }
    )

    assert ctx.bot.sent == [(f"[CQ:at,qq={OTHER}] 获得了龙王标识！", MsgMeta("group", 0, GROUP, 0))]
    assert ctx.bot.calls == []
    assert ctx.bot.injected == []
    assert ctx.logger.messages("info") == [f"talkative at group {GROUP}"]


async def test_talkative_accepts_string_ids(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("talkative", ctx)
    await plugin.on_event(
        {"honor_type": "talkative", "group_id": str(GROUP), "user_id": str(OTHER)}
    )
    assert ctx.bot.sent == [(f"[CQ:at,qq={OTHER}] 获得了龙王标识！", MsgMeta("group", 0, GROUP, 0))]


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"post_type": "notice", "notice_type": "notify", "sub_type": "honor"},
        {"post_type": "notice", "notice_type": "notify", "honor_type": "performer"},
        {"post_type": "notice", "notice_type": "notify", "honor_type": "talkative2"},
        {"post_type": "notice", "notice_type": "notify", "honor_type": None},
        {"post_type": "message", "message_type": "group", "group_id": GROUP, "user_id": OTHER},
    ],
)
async def test_talkative_ignores_nonmatching_events(tmp_path: Path, event: dict[str, Any]) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("talkative", ctx)
    await plugin.on_event(event)
    assert ctx.bot.sent == []
    assert ctx.bot.calls == []
    assert ctx.logger.records == []


# ---------------------------------------------------------------------------
# poke
# ---------------------------------------------------------------------------
def write_poke_config(ctx: FakeCtx, data: Any) -> None:
    (ctx.config_dir / "poke.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )


async def test_poke_creates_default_config_and_answers_group_poke(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("poke", ctx)
    plugin._clock = FakeClock(100.0)

    config_path = ctx.config_dir / "poke.json"
    assert config_path.is_file()
    assert json.loads(config_path.read_text(encoding="utf-8")) == {"users": [], "groups": []}

    await plugin.on_event(poke_event())

    assert ctx.bot.calls == [("group_poke", {"group_id": GROUP, "user_id": OTHER})]
    assert ctx.bot.sent == [("给你一拳", MsgMeta("group", 0, GROUP, 0))]
    # group_poke must happen before the text reply.
    assert ctx.bot.order == [("call", "group_poke"), ("send", "给你一拳")]
    assert ctx.bot.injected == []


@pytest.mark.parametrize(
    "event",
    [
        {},
        # target is somebody else, not the bot
        poke_event(target_id=OTHER),
        # missing target_id
        {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": GROUP,
            "user_id": OTHER,
        },
        # private poke: no group_id -> ignored (only group pokes count)
        {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "user_id": OTHER,
            "target_id": BOT_QQ,
        },
        # another notify sub_type
        {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "dice",
            "group_id": GROUP,
            "user_id": OTHER,
            "target_id": BOT_QQ,
        },
        # sub_type missing
        {
            "post_type": "notice",
            "notice_type": "notify",
            "group_id": GROUP,
            "user_id": OTHER,
            "target_id": BOT_QQ,
        },
    ],
)
# Message events never reach on_event(): the runtime only forwards request/notice
# events.  That filtering is covered by the runtime integration test below.
async def test_poke_ignores_nonmatching_events(tmp_path: Path, event: dict[str, Any]) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("poke", ctx)
    plugin._clock = FakeClock(100.0)
    await plugin.on_event(event)
    assert ctx.bot.calls == []
    assert ctx.bot.sent == []


async def test_poke_exclusions_and_reload_state(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    write_poke_config(ctx, {"users": [OTHER, "20004", "bad", True], "groups": [30002, "oops", -5]})
    plugin = await load_plugin("poke", ctx)
    clock = FakeClock(100.0)
    plugin._clock = clock

    assert plugin.no_poke_users == frozenset({OTHER, 20004})
    assert plugin.no_poke_groups == frozenset({30002})

    # Excluded user, excluded numeric-string user and excluded group: no reaction.
    await plugin.on_event(poke_event(user_id=OTHER))
    await plugin.on_event(poke_event(user_id=20004))
    await plugin.on_event(poke_event(group_id=30002))
    assert ctx.bot.calls == []
    assert ctx.bot.sent == []

    # Other users/groups are still answered (filtered pokes did not start the cooldown).
    await plugin.on_event(poke_event(user_id=20003, group_id=30003))
    assert ctx.bot.calls == [("group_poke", {"group_id": 30003, "user_id": 20003})]
    assert ctx.bot.sent == [("给你一拳", MsgMeta("group", 0, 30003, 0))]

    # reload_state re-reads poke.json and applies new exclusions.
    write_poke_config(ctx, {"users": [20003], "groups": [30003]})
    assert await plugin.reload_state(None) is True
    clock.now = 200.0
    await plugin.on_event(poke_event(user_id=20003, group_id=30003))
    assert len(ctx.bot.calls) == 1
    assert len(ctx.bot.sent) == 1

    await plugin.on_event(poke_event(user_id=OTHER, group_id=GROUP))
    assert len(ctx.bot.calls) == 2
    assert ctx.bot.calls[-1] == ("group_poke", {"group_id": GROUP, "user_id": OTHER})


@pytest.mark.parametrize(
    "config",
    [
        {"users": "not-a-list", "groups": None},
        {"users": [], "groups": []},
        {},
        [],
        None,
    ],
)
async def test_poke_tolerates_odd_config_shapes(tmp_path: Path, config: Any) -> None:
    ctx = make_ctx(tmp_path)
    write_poke_config(ctx, config)
    plugin = await load_plugin("poke", ctx)  # must not raise
    assert plugin.no_poke_users == frozenset()
    assert plugin.no_poke_groups == frozenset()

    plugin._clock = FakeClock(100.0)
    await plugin.on_event(poke_event())
    assert ctx.bot.calls == [("group_poke", {"group_id": GROUP, "user_id": OTHER})]


async def test_poke_survives_unreadable_config(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    (ctx.config_dir / "poke.json").write_text("{ this is not json", encoding="utf-8")

    plugin = await load_plugin("poke", ctx)  # must not raise
    assert plugin.no_poke_users == frozenset()
    assert plugin.no_poke_groups == frozenset()
    assert ctx.logger.messages("warning")

    plugin._clock = FakeClock(100.0)
    await plugin.on_event(poke_event())
    assert ctx.bot.calls == [("group_poke", {"group_id": GROUP, "user_id": OTHER})]

    # A later successful reload_state replaces the empty defaults.
    write_poke_config(ctx, {"users": [OTHER], "groups": []})
    assert await plugin.reload_state(None) is True
    assert plugin.no_poke_users == frozenset({OTHER})


async def test_poke_global_cooldown_is_three_seconds(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("poke", ctx)
    clock = FakeClock(100.0)
    plugin._clock = clock

    await plugin.on_event(poke_event())
    assert len(ctx.bot.calls) == 1
    assert len(ctx.bot.sent) == 1

    clock.now = 101.0
    await plugin.on_event(
        poke_event(user_id=20003, group_id=30003)
    )  # other user/group, still throttled
    clock.now = 102.999
    await plugin.on_event(poke_event())
    assert len(ctx.bot.calls) == 1
    assert len(ctx.bot.sent) == 1

    clock.now = 103.0  # exactly 3s later: allowed again
    await plugin.on_event(poke_event(user_id=20003, group_id=30003))
    assert len(ctx.bot.calls) == 2
    assert len(ctx.bot.sent) == 2
    assert ctx.bot.calls[-1] == ("group_poke", {"group_id": 30003, "user_id": 20003})
    assert ctx.bot.sent[-1] == ("给你一拳", MsgMeta("group", 0, 30003, 0))


async def test_poke_cooldown_starts_at_zero_and_ignores_filtered_pokes(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    write_poke_config(ctx, {"users": [20004], "groups": []})
    plugin = await load_plugin("poke", ctx)
    clock = FakeClock(0.0)  # monotonic clock can legitimately begin at 0
    plugin._clock = clock

    # A poke aimed elsewhere must neither answer nor start the cooldown.
    await plugin.on_event(poke_event(target_id=OTHER, user_id=20003))
    assert ctx.bot.calls == []

    clock.now = 0.5
    await plugin.on_event(poke_event())  # first real poke at t=0.5
    assert len(ctx.bot.calls) == 1
    assert len(ctx.bot.sent) == 1

    # Excluded users are filtered before the cooldown and must not reset it.
    clock.now = 2.0
    await plugin.on_event(poke_event(user_id=20004))

    # A normal poke blocked by the cooldown must not extend it either.
    clock.now = 2.5
    await plugin.on_event(poke_event())
    assert len(ctx.bot.calls) == 1

    # 3.0s after the first real poke: allowed again.
    clock.now = 3.5
    await plugin.on_event(poke_event())
    assert len(ctx.bot.calls) == 2
    assert len(ctx.bot.sent) == 2


async def test_poke_default_clock_reads_time_monotonic(tmp_path: Path, monkeypatch: Any) -> None:
    from types import SimpleNamespace

    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("poke", ctx)
    now = [500.0]
    # Replace the plugin module's ``time`` reference only (not the global module).
    monkeypatch.setattr(plugin_module("poke"), "time", SimpleNamespace(monotonic=lambda: now[0]))

    await plugin.on_event(poke_event())
    assert len(ctx.bot.calls) == 1

    now[0] = 502.0
    await plugin.on_event(poke_event())
    assert len(ctx.bot.calls) == 1

    now[0] = 503.0
    await plugin.on_event(poke_event())
    assert len(ctx.bot.calls) == 2


@pytest.mark.parametrize(
    "failure", ["exception", "failed_response", "msg_response", "retcode_only"]
)
async def test_poke_group_poke_failure_is_logged_and_text_is_still_sent(
    tmp_path: Path, failure: str
) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("poke", ctx)
    clock = FakeClock(100.0)
    plugin._clock = clock

    if failure == "exception":

        def handler(action: str, payload: Any) -> Any:
            raise OneBotError("Connect to OneBot failed: unsupported action")

        ctx.bot.call_handler = handler
    elif failure == "failed_response":
        ctx.bot.call_handler = lambda action, payload: {
            "status": "failed",
            "retcode": 1404,
            "wording": "action not found",
            "data": None,
        }
    elif failure == "msg_response":
        ctx.bot.call_handler = lambda action, payload: {
            "status": "failed",
            "retcode": 1,
            "msg": "unsupported",
            "data": None,
        }
    else:
        ctx.bot.call_handler = lambda action, payload: {"retcode": 0, "data": {"message_id": 1}}

    if failure == "retcode_only":
        # A retcode-only failure response (no "status" field, nonzero retcode).
        ctx.bot.call_handler = lambda action, payload: {"retcode": 100, "data": None}
        await plugin.on_event(poke_event())
        assert ctx.logger.messages("warning")
    else:
        await plugin.on_event(poke_event())  # must not raise

    assert ctx.bot.sent == [("给你一拳", MsgMeta("group", 0, GROUP, 0))]
    assert ctx.logger.messages("warning"), "the failure must be logged"
    assert len(ctx.bot.calls) == 1

    # The cooldown was consumed before the API calls, so a retry is throttled.
    clock.advance(1.0)
    await plugin.on_event(poke_event())
    assert len(ctx.bot.calls) == 1
    assert len(ctx.bot.sent) == 1


async def test_poke_success_response_does_not_warn(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("poke", ctx)
    plugin._clock = FakeClock(100.0)
    await plugin.on_event(poke_event())
    assert ctx.bot.sent == [("给你一拳", MsgMeta("group", 0, GROUP, 0))]
    assert ctx.logger.messages("warning") == []
    assert ctx.logger.messages("error") == []


async def test_poke_send_failure_is_logged_not_raised(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("poke", ctx)
    plugin._clock = FakeClock(100.0)
    ctx.bot.send_error = OneBotError("send_msg failed")

    await plugin.on_event(poke_event())  # must not raise

    assert ctx.bot.calls == [("group_poke", {"group_id": GROUP, "user_id": OTHER})]
    assert ctx.bot.sent == []
    warns = ctx.logger.messages("warning")
    assert any("send_msg failed" in text for text in warns)


# ---------------------------------------------------------------------------
# nativeQuery - permissions / prefix
# ---------------------------------------------------------------------------
async def test_native_query_requires_operator(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {"status": "ok"}

    for user_id in (OTHER, 0, 99999):
        msg, meta = make_message('.nq get_group_info {"group_id": 30001}', user_id=user_id)
        await plugin.on_message(msg, meta)

    assert ctx.bot.calls == []
    assert ctx.bot.sent == []


@pytest.mark.parametrize(
    "text",
    [
        "hello",
        " .nq get_group_info {}",
        "nq get_group_info {}",
        "[CQ:at,qq=10000] .nq get_group_info {}",
        ".nx get_group_info {}",
        ".NQ get_group_info {}",
        "get_status",
    ],
)
async def test_native_query_ignores_non_prefix_messages(tmp_path: Path, text: str) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {"status": "ok"}

    msg, meta = make_message(text)
    await plugin.on_message(msg, meta)

    assert ctx.bot.calls == []
    assert ctx.bot.sent == []


async def test_native_query_prefix_matches_like_cpp_without_word_boundary(tmp_path: Path) -> None:
    # cmd_match_prefix(".nq") is a plain starts_with in C++: ".nqfoo" is a query
    # whose endpoint token is "foo".  Only the extracted action name is sent.
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {"status": "ok", "retcode": 0, "data": None}

    msg, meta = make_message(".nqcustom_action {}")
    await plugin.on_message(msg, meta)

    assert ctx.bot.calls == [("custom_action", {})]
    assert len(ctx.bot.sent) == 1
    assert ctx.bot.sent[0][1] == meta


# ---------------------------------------------------------------------------
# nativeQuery - call, payload parsing and formatting
# ---------------------------------------------------------------------------
async def test_native_query_calls_endpoint_and_returns_styled_cq_encoded_json(
    tmp_path: Path,
) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {
        "status": "ok",
        "retcode": 0,
        "data": {"message_id": 1},
    }

    msg, meta = make_message('.nq get_group_info {"group_id": 30001, "no_cache": true}')
    await plugin.on_message(msg, meta)

    assert ctx.bot.calls == [("get_group_info", {"group_id": 30001, "no_cache": True})]
    assert len(ctx.bot.sent) == 1
    sent_text, sent_meta = ctx.bot.sent[0]
    assert sent_meta == meta

    expected = (
        '{\n\t"data" : \n\t{\n\t\t"message_id" : 1\n\t},\n\t"retcode" : 0,\n\t"status" : "ok"\n}'
    )
    assert cq_decode(sent_text) == expected
    assert sent_text == cq_encode(expected)
    # Commas, brackets and ampersands are CQ-encoded; braces and quotes are not.
    assert "&#44;" in sent_text
    assert "[" not in sent_text and "]" not in sent_text
    assert ctx.logger.messages("error") == []


async def test_native_query_styled_output_matches_jsoncpp_layout(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    response = {
        "z": [1, 2, 3],
        "a": {"b": [], "c": {}},
        "m": [{"k": 1}, {"k": 2}],
        "t": True,
        "f": False,
        "n": None,
        "text": '中文 & <x> "quoted"',
        "nums": [1, 2.5, -3],
    }
    ctx.bot.call_handler = lambda action, payload: response

    msg, meta = make_message(".nq get_everything {}")
    await plugin.on_message(msg, meta)

    expected = (
        "{\n"
        '\t"a" : \n'
        "\t{\n"
        '\t\t"b" : [],\n'
        '\t\t"c" : {}\n'
        "\t},\n"
        '\t"f" : false,\n'
        '\t"m" : \n'
        "\t[\n"
        "\t\t{\n"
        '\t\t\t"k" : 1\n'
        "\t\t},\n"
        "\t\t{\n"
        '\t\t\t"k" : 2\n'
        "\t\t}\n"
        "\t],\n"
        '\t"n" : null,\n'
        '\t"nums" : \n'
        "\t[\n"
        "\t\t1,\n"
        "\t\t2.5,\n"
        "\t\t-3\n"
        "\t],\n"
        '\t"t" : true,\n'
        '\t"text" : "\\u4e2d\\u6587 & <x> \\"quoted\\"",\n'
        '\t"z" : \n'
        "\t[\n"
        "\t\t1,\n"
        "\t\t2,\n"
        "\t\t3\n"
        "\t]\n"
        "}"
    )
    sent_text = ctx.bot.sent[0][0]
    assert cq_decode(sent_text) == expected
    assert sent_text == cq_encode(expected)
    # Raw JSON punctuation must not survive in the outbound CQ string.
    assert "[" not in sent_text and "]" not in sent_text
    assert "&amp;" in sent_text


async def test_native_query_long_arrays_are_multiline(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    items = [f"item-{index:04d}" for index in range(8)]
    nums = list(range(25))
    ctx.bot.call_handler = lambda action, payload: {"items": items, "nums": nums}

    msg, meta = make_message(".nq get_everything {}")
    await plugin.on_message(msg, meta)

    expected = (
        "{\n"
        '\t"items" : \n'
        "\t[\n" + ",\n".join(f'\t\t"{item}"' for item in items) + "\n\t],\n"
        '\t"nums" : \n'
        "\t[\n" + ",\n".join(f"\t\t{number}" for number in nums) + "\n\t]\n"
        "}"
    )
    assert cq_decode(ctx.bot.sent[0][0]) == expected


async def test_native_query_decodes_cq_and_accepts_multiline_payload(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {"echo": payload}

    msg, meta = make_message(
        '.nq send_msg {\n  "message": "[CQ:at&#44;qq=1] &amp; &#91;x&#93;",\n  "user_id": 123\n}'
    )
    await plugin.on_message(msg, meta)

    assert ctx.bot.calls == [("send_msg", {"message": "[CQ:at,qq=1] & [x]", "user_id": 123})]
    expected = (
        '{\n\t"echo" : \n\t{\n\t\t"message" : "[CQ:at,qq=1] & [x]",\n\t\t"user_id" : 123\n\t}\n}'
    )
    sent_text = ctx.bot.sent[0][0]
    assert cq_decode(sent_text) == expected
    assert sent_text == cq_encode(expected)


@pytest.mark.parametrize(
    ("body", "expected_payload"),
    [
        ("", None),
        ("   ", None),
        ("null", None),
        ('{"a": [1, 2], "b": {"c": true}}', {"a": [1, 2], "b": {"c": True}}),
        ("[1, 2, 3]", [1, 2, 3]),
        ('"text"', "text"),
        ("true", True),
        ("1.5", 1.5),
    ],
)
async def test_native_query_payload_forms(tmp_path: Path, body: str, expected_payload: Any) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {"status": "ok", "retcode": 0, "data": None}

    msg, meta = make_message(f".nq custom_action {body}")
    await plugin.on_message(msg, meta)

    assert ctx.bot.calls == [("custom_action", expected_payload)]
    assert len(ctx.bot.sent) == 1


@pytest.mark.parametrize(
    ("text", "endpoint", "payload"),
    [
        ('.nq get_group_info\t{"group_id": 1}', "get_group_info", {"group_id": 1}),
        (
            '.nq   get_group_info   \n\n  {"group_id": 1}\n',
            "get_group_info",
            {"group_id": 1},
        ),
        ('.nq get_group_info\r\n{"group_id": 1}\r\n', "get_group_info", {"group_id": 1}),
    ],
)
async def test_native_query_whitespace_handling(
    tmp_path: Path, text: str, endpoint: str, payload: Any
) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {"status": "ok", "retcode": 0, "data": None}

    msg, meta = make_message(text)
    await plugin.on_message(msg, meta)

    assert ctx.bot.calls == [(endpoint, payload)]
    assert len(ctx.bot.sent) == 1


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (None, "null"),
        ({}, "{}"),
        ([], "[]"),
        ({"flag": True}, '{\n\t"flag" : true\n}'),
        ("null", "null"),
        ('{"status": "ok", "retcode": 0}', '{\n\t"retcode" : 0,\n\t"status" : "ok"\n}'),
    ],
)
async def test_native_query_formats_various_responses(
    tmp_path: Path, response: Any, expected: str
) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: response

    msg, meta = make_message(".nq get_status {}")
    await plugin.on_message(msg, meta)

    assert ctx.bot.sent == [(cq_encode(expected), meta)]


@pytest.mark.parametrize(
    "endpoint",
    ["get_group_info", "get_group_info.v2", "_get_group_notice", "send-group-msg", "action123"],
)
async def test_native_query_accepts_plain_action_names(tmp_path: Path, endpoint: str) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {"status": "ok", "retcode": 0, "data": None}

    msg, meta = make_message(f".nq {endpoint} {{}}")
    await plugin.on_message(msg, meta)

    assert ctx.bot.calls == [(endpoint, {})]
    assert len(ctx.bot.sent) == 1


# ---------------------------------------------------------------------------
# nativeQuery - rejected / failing queries
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        ".nq",
        ".nq   ",
        ".nq get_group_info {not json}",
        '.nq get_group_info {"a": 1} trailing',
        '.nq get_group_info {"a": }',
        ".nq get_group_info\nnot-json",
        ".nq /get_group_info {}",
        ".nq ../get_login_info {}",
        ".nq get..group_info {}",
        ".nq http://127.0.0.1:9999/steal {}",
        ".nq get_group_info?x=1 {}",
        ".nq get_group_info#frag {}",
        ".nq get_group_info/extra {}",
        ".nq .. {}",
        ".nq @bad {}",
        ".nq get_group_info{}",
    ],
)
async def test_native_query_rejects_bad_queries_without_api_call(tmp_path: Path, text: str) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {"should": "not be called"}

    msg, meta = make_message(text)
    await plugin.on_message(msg, meta)

    assert ctx.bot.calls == []
    assert len(ctx.bot.sent) == 1
    reply, reply_meta = ctx.bot.sent[0]
    assert reply.startswith("nativeQuery 出错:")
    assert reply_meta == meta
    assert ctx.logger.messages("error"), "rejected query must be logged as an error"


async def test_native_query_rejects_overlong_endpoint(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    long_endpoint = "a" * 200
    msg, meta = make_message(f".nq {long_endpoint} {{}}")
    await plugin.on_message(msg, meta)
    assert ctx.bot.calls == []
    assert ctx.bot.sent[0][0].startswith("nativeQuery 出错:")


async def test_native_query_reports_api_errors_like_cpp(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)

    def raising(action: str, payload: Any) -> Any:
        raise OneBotError("Connect to http://127.0.0.1:1/get_status failed: refused")

    ctx.bot.call_handler = raising
    msg, meta = make_message(".nq get_status {}")
    await plugin.on_message(msg, meta)  # must not raise

    detail = "Connect to http://127.0.0.1:1/get_status failed: refused"
    assert ctx.bot.calls == [("get_status", {})]
    assert ctx.bot.sent == [(f"nativeQuery 出错: {detail}", meta)]
    assert ctx.logger.messages("error") == [f"nativeQuery: exception: {detail}"]


async def test_native_query_reports_generic_exception_with_type_fallback(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)

    def raising(action: str, payload: Any) -> Any:
        raise RuntimeError()

    ctx.bot.call_handler = raising
    msg, meta = make_message(".nq get_status {}")
    await plugin.on_message(msg, meta)

    assert ctx.bot.sent == [("nativeQuery 出错: RuntimeError", meta)]
    assert ctx.logger.messages("error") == ["nativeQuery: exception: RuntimeError"]


async def test_native_query_send_failure_does_not_escape(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    ctx.bot.call_handler = lambda action, payload: {"status": "ok", "retcode": 0, "data": None}
    ctx.bot.send_error = OneBotError("send boom")

    msg, meta = make_message(".nq get_status {}")
    await plugin.on_message(msg, meta)  # must not raise

    errors = ctx.logger.messages("error")
    assert any("send boom" in text for text in errors)


# ---------------------------------------------------------------------------
# nativeQuery - help gating
# ---------------------------------------------------------------------------
async def test_native_query_help_is_op_private_admin_only(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    plugin = await load_plugin("nativeQuery", ctx)
    expected = "nativeQuery: OP-only raw OneBot API call\n.nq endpoint {json payload}"

    op_private = MsgMeta("private", OP, 0, 0)
    assert await plugin.help(op_private, HelpLevel.BOT_ADMIN) == expected
    assert await plugin.help(op_private, "bot_admin") == expected

    # Public / group-admin help and non-private chats get nothing.
    assert await plugin.help(op_private) == ""
    assert await plugin.help(op_private, HelpLevel.PUBLIC_ONLY) == ""
    assert await plugin.help(op_private, HelpLevel.GROUP_ADMIN) == ""
    assert await plugin.help(None, HelpLevel.BOT_ADMIN) == ""
    assert await plugin.help(MsgMeta("group", OP, GROUP, 0), HelpLevel.BOT_ADMIN) == ""
    assert await plugin.help(MsgMeta("internal", OP, 0, 0), HelpLevel.BOT_ADMIN) == ""
    # A non-operator asking privately is not shown the admin help.
    assert await plugin.help(MsgMeta("private", OTHER, 0, 0), HelpLevel.BOT_ADMIN) == ""
    assert await plugin.help(MsgMeta("private", OTHER, 0, 0)) == ""


# ---------------------------------------------------------------------------
# Runtime integration (real dispatch + fake OneBot HTTP API)
# ---------------------------------------------------------------------------
OBSERVER_CODE = """
from shinxbot import Plugin


class Observer(Plugin):
    name = "observer"

    async def on_message(self, message, meta):
        if meta.message_type == "internal":
            await self.ctx.bot.send(
                f"internal:{meta.message_id}:{message.text}:{meta.user_id}:{meta.group_id}",
                meta.for_group(12345),
            )


PLUGIN = Observer
"""


def write_observer(root: Path) -> None:
    directory = root / "plugins" / "observer"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.py").write_text(OBSERVER_CODE, encoding="utf-8")


async def start_runtime(fake_onebot: Any, tmp_path: Path, enabled: list[str]) -> BotRuntime:
    paths = RuntimePaths.at(tmp_path)
    paths.core_data_dir.mkdir(parents=True, exist_ok=True)
    # Pre-seed the registry so only the plugins under test are loaded (other
    # built-ins added by the project are not exercised here).
    (paths.core_data_dir / "plugins.json").write_text(
        json.dumps({"version": 1, "enabled": enabled, "external": {}}), encoding="utf-8"
    )
    config = AppConfig()
    config.onebot.api_base = fake_onebot.api_base
    config.onebot.listen_port = 0
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.access_token = "test-token"
    config.onebot.request_timeout = 5.0
    config.admin.operators = [OP]
    config.recovery.enabled = False
    runtime = BotRuntime(paths, config)
    await runtime.start()
    return runtime


def private_event(text: str, uid: int = OP, mid: int = 1) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


def group_event(text: str, uid: int = OP, gid: int = GROUP, mid: int = 2) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": gid,
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


async def test_runtime_friendadd_and_groupinvite_reach_internal_pipeline(
    fake_onebot: Any, tmp_path: Path
) -> None:
    write_observer(tmp_path)
    runtime = await start_runtime(fake_onebot, tmp_path, ["friendadd", "groupinvite", "observer"])
    try:
        assert {"friendadd", "groupinvite", "observer"} <= set(runtime.manager.active)
        fake_onebot.clear()

        await runtime.submit_event(
            {
                "post_type": "request",
                "request_type": "friend",
                "user_id": OTHER,
                "flag": "flag-friend",
                "comment": "hi",
            }
        )
        msgs = fake_onebot.sent_messages()
        assert [msg["message"] for msg in msgs] == [f"internal:1001:flag-friend:{OTHER}:0"]
        assert msgs[0]["group_id"] == 12345
        assert msgs[0]["message_type"] == "group"
        assert msgs[0]["user_id"] == 0
        fake_onebot.clear()

        await runtime.submit_event(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "invite",
                "group_id": GROUP,
                "user_id": OTHER,
                "flag": "flag-invite",
            }
        )
        msgs = fake_onebot.sent_messages()
        assert [msg["message"] for msg in msgs] == [f"internal:1002:flag-invite:{OTHER}:{GROUP}"]
        fake_onebot.clear()

        # Non-matching events must not inject anything.
        await runtime.submit_event(
            {"post_type": "request", "request_type": "friend", "user_id": OTHER}
        )
        await runtime.submit_event(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "add",
                "group_id": GROUP,
                "user_id": OTHER,
                "flag": "x",
            }
        )
        await runtime.submit_event(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": GROUP,
                "user_id": OTHER,
            }
        )
        assert fake_onebot.sent_messages() == []
        assert fake_onebot.calls == []
    finally:
        await runtime.stop()


async def test_runtime_friendadd_and_groupinvite_are_approved_by_auto_approve(
    fake_onebot: Any, tmp_path: Path
) -> None:
    """End-to-end: request event -> event plugin -> internal 1001/1002 -> auto_approve."""

    runtime = await start_runtime(
        fake_onebot, tmp_path, ["friendadd", "groupinvite", "auto_approve"]
    )
    try:
        assert {"friendadd", "groupinvite", "auto_approve"} <= set(runtime.manager.active)
        fake_onebot.clear()

        await runtime.submit_event(
            {
                "post_type": "request",
                "request_type": "friend",
                "user_id": OTHER,
                "flag": "flag-friend-1",
                "comment": "hello",
            }
        )
        assert fake_onebot.find(
            "set_friend_add_request", flag="flag-friend-1", sub_type="add", approve=True
        )
        # The internal message is not answered in chat by auto_approve.
        assert fake_onebot.find("send_msg") == []
        fake_onebot.clear()

        await runtime.submit_event(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "invite",
                "group_id": GROUP,
                "user_id": OTHER,
                "flag": "flag-invite-1",
            }
        )
        assert fake_onebot.find(
            "set_group_add_request", flag="flag-invite-1", sub_type="invite", approve=True
        )
        assert fake_onebot.find("send_msg") == []
        fake_onebot.clear()

        # With auto approval switched off the event is still forwarded as an
        # internal message, but no OneBot approval call is made.
        config_file = tmp_path / "config" / "plugins" / "auto_approve" / "auto_approve.json"
        config_file.write_text(
            json.dumps({"auto_friend": False, "auto_group_invite": False}),
            encoding="utf-8",
        )
        result = await runtime.manager.reload_state("auto_approve", None)
        assert result.ok
        await runtime.submit_event(
            {
                "post_type": "request",
                "request_type": "friend",
                "user_id": OTHER,
                "flag": "flag-friend-2",
            }
        )
        await runtime.submit_event(
            {
                "post_type": "request",
                "request_type": "group",
                "sub_type": "invite",
                "group_id": GROUP,
                "user_id": OTHER,
                "flag": "flag-invite-2",
            }
        )
        assert fake_onebot.find("set_friend_add_request") == []
        assert fake_onebot.find("set_group_add_request") == []
    finally:
        await runtime.stop()


async def test_runtime_memberchange_talkative_and_poke(fake_onebot: Any, tmp_path: Path) -> None:
    write_observer(tmp_path)
    runtime = await start_runtime(
        fake_onebot, tmp_path, ["memberchange", "talkative", "poke", "observer"]
    )
    try:
        assert {"memberchange", "talkative", "poke", "observer"} <= set(runtime.manager.active)
        fake_onebot.roles[(GROUP, OTHER)] = "member"
        fake_onebot.nicknames[OTHER] = "小明"
        fake_onebot.clear()

        # group_increase -> username lookup + internal welcome (1000) -> observer
        await runtime.submit_event(
            {
                "post_type": "notice",
                "notice_type": "group_increase",
                "group_id": GROUP,
                "user_id": OTHER,
                "operator_id": OP,
            }
        )
        msgs = fake_onebot.sent_messages()
        assert [msg["message"] for msg in msgs] == [f"internal:1000::{OTHER}:{GROUP}"]
        assert fake_onebot.find("get_group_member_info", user_id=OTHER, group_id=GROUP)
        fake_onebot.clear()

        # group_decrease -> username lookup + log only, no message
        await runtime.submit_event(
            {
                "post_type": "notice",
                "notice_type": "group_decrease",
                "group_id": GROUP,
                "user_id": OTHER,
                "operator_id": OP,
            }
        )
        assert fake_onebot.sent_messages() == []
        assert fake_onebot.find("get_group_member_info", user_id=OTHER, group_id=GROUP)
        assert fake_onebot.find("group_poke") == []
        fake_onebot.clear()

        # talkative honour -> group at message
        await runtime.submit_event(
            {
                "post_type": "notice",
                "notice_type": "notify",
                "sub_type": "honor",
                "honor_type": "talkative",
                "group_id": GROUP,
                "user_id": OTHER,
                "target_id": OTHER,
            }
        )
        msgs = fake_onebot.sent_messages()
        assert [msg["message"] for msg in msgs] == [f"[CQ:at,qq={OTHER}] 获得了龙王标识！"]
        assert msgs[0]["group_id"] == GROUP
        assert msgs[0]["message_type"] == "group"
        assert msgs[0]["user_id"] == 0
        fake_onebot.clear()

        # message events are never delivered to event plugins, even with sub_type poke
        await runtime.submit_event(
            {
                "post_type": "message",
                "message_type": "group",
                "group_id": GROUP,
                "user_id": OTHER,
                "message_id": 77,
                "message": "hello",
                "raw_message": "hello",
                "sub_type": "poke",
                "target_id": 10000,
            }
        )
        assert fake_onebot.calls == []
        fake_onebot.clear()

        # group poke to the bot: group_poke action first, then the text reply
        poke = {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": GROUP,
            "user_id": OTHER,
            "target_id": 10000,
        }
        await runtime.submit_event(poke)
        actions = [call["action"] for call in fake_onebot.calls]
        assert actions == ["group_poke", "send_msg"]
        assert fake_onebot.find("group_poke", group_id=GROUP, user_id=OTHER)
        msgs = fake_onebot.sent_messages()
        assert [msg["message"] for msg in msgs] == ["给你一拳"]
        assert msgs[0]["group_id"] == GROUP
        assert msgs[0]["message_type"] == "group"
        assert msgs[0]["user_id"] == 0
        fake_onebot.clear()

        # second poke within the global 3 second cooldown is ignored
        await runtime.submit_event({**poke, "user_id": 20003})
        assert fake_onebot.find("group_poke") == []
        assert fake_onebot.sent_messages() == []
    finally:
        await runtime.stop()


async def test_runtime_native_query_permissions_help_and_formatting(
    fake_onebot: Any, tmp_path: Path
) -> None:
    runtime = await start_runtime(fake_onebot, tmp_path, ["nativeQuery"])
    try:
        assert "nativeQuery" in runtime.manager.active
        fake_onebot.clear()

        # Non-OP users cannot use .nq ...
        await runtime.submit_event(
            private_event('.nq get_group_info {"group_id": 30001}', uid=OTHER)
        )
        assert fake_onebot.calls == []

        # ... and only see the generic "no help" reply for /help nativeQuery.
        await runtime.submit_event(private_event("/help nativeQuery", uid=OTHER))
        replies = fake_onebot.find("send_msg", user_id=OTHER)
        assert replies
        assert "nativeQuery: OP-only" not in replies[-1]["message"]
        assert "暂无可用的帮助信息" in replies[-1]["message"]
        fake_onebot.clear()

        # OP private: /help nativeQuery shows the admin help text.
        await runtime.submit_event(private_event("/help nativeQuery", uid=OP))
        reply = fake_onebot.find("send_msg", user_id=OP)[-1]["message"]
        assert reply.strip() == (
            "nativeQuery: OP-only raw OneBot API call\n.nq endpoint {json payload}"
        )

        # The same help text is part of the private OP admin help.
        fake_onebot.clear()
        await runtime.submit_event(private_event("/管理帮助", uid=OP))
        admin_help = fake_onebot.find("send_msg", user_id=OP)[-1]["message"]
        assert "nativeQuery: OP-only raw OneBot API call" in admin_help
        assert ".nq endpoint {json payload}" in admin_help
        fake_onebot.clear()

        # OP private raw query: payload reaches the OneBot API, formatted response comes back.
        await runtime.submit_event(
            private_event('.nq get_group_info {"group_id": 30001, "no_cache": true}', uid=OP)
        )
        assert fake_onebot.find("get_group_info", group_id=30001, no_cache=True)
        reply = fake_onebot.find("send_msg", user_id=OP)[-1]
        expected = (
            "{\n"
            '\t"data" : \n'
            "\t{\n"
            '\t\t"message_id" : 1\n'
            "\t},\n"
            '\t"retcode" : 0,\n'
            '\t"status" : "ok"\n'
            "}"
        )
        assert reply["message"] == cq_encode(expected)
        assert reply["message_type"] == "private"
        assert reply["user_id"] == OP
        fake_onebot.clear()

        # OP in a group may also use .nq (help is what stays private-only).
        await runtime.submit_event(
            group_event('.nq get_group_info {"group_id": 30001}', uid=OP, gid=GROUP)
        )
        assert fake_onebot.find("get_group_info", group_id=30001)
        reply = fake_onebot.find("send_msg", group_id=GROUP)[-1]
        assert reply["message"] == cq_encode(expected)
        assert reply["message_type"] == "group"
        fake_onebot.clear()

        # Non-OP group usage is ignored.
        await runtime.submit_event(
            group_event('.nq get_group_info {"group_id": 30001}', uid=OTHER, gid=GROUP)
        )
        assert fake_onebot.calls == []
        fake_onebot.clear()

        # Missing endpoint: error reply, no OneBot API action.
        await runtime.submit_event(private_event(".nq", uid=OP))
        reply = fake_onebot.find("send_msg", user_id=OP)[-1]["message"]
        assert reply.startswith("nativeQuery 出错:")
        assert [call["action"] for call in fake_onebot.calls] == ["send_msg"]
        fake_onebot.clear()

        # Invalid JSON payload: error reply, no OneBot API action.
        await runtime.submit_event(private_event(".nq get_group_info {broken", uid=OP))
        reply = fake_onebot.find("send_msg", user_id=OP)[-1]["message"]
        assert reply.startswith("nativeQuery 出错:")
        assert [call["action"] for call in fake_onebot.calls] == ["send_msg"]
        fake_onebot.clear()

        # Dangerous endpoint: error reply, no OneBot API action.
        await runtime.submit_event(private_event(".nq http://evil.example/x {}", uid=OP))
        reply = fake_onebot.find("send_msg", user_id=OP)[-1]["message"]
        assert reply.startswith("nativeQuery 出错:")
        assert [call["action"] for call in fake_onebot.calls] == ["send_msg"]
    finally:
        await runtime.stop()
