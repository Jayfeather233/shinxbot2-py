"""Tests for the NGgame and guessletter built-in plugin ports.

The gameplay tests drive the plugins through a fake ``ctx`` that mirrors the
``BotFacade`` methods used by the plugins, so every outbound message (including
private notifications and emoji-reaction fallbacks) is recorded deterministically.
A final integration test loads both plugins through the real runtime and a
FakeOneBot HTTP server.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from shinxbot import Message, MsgMeta
from shinxbot.config import AppConfig
from shinxbot.cq import trim
from shinxbot.paths import RuntimePaths
from shinxbot.runtime import BotRuntime
from shinxbot_plugins import guessletter as guessletter_module
from shinxbot_plugins.guessletter import PLUGIN as GL_PLUGIN
from shinxbot_plugins.guessletter import _norm_answer, _norm_key, _spaced_mask
from shinxbot_plugins.NGgame import PLUGIN as NG_PLUGIN
from shinxbot_plugins.NGgame import GameState

# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------


class Sent(NamedTuple):
    message_type: str
    group_id: int
    user_id: int
    text: str


class NullLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.infos: list[str] = []
        self.errors: list[str] = []

    def info(self, message: str) -> None:
        self.infos.append(str(message))

    def warning(self, message: str) -> None:
        self.warnings.append(str(message))

    warn = warning

    def error(self, message: str) -> None:
        self.errors.append(str(message))


class FakeBot:
    """Small async stand-in for BotFacade covering the methods these plugins use."""

    def __init__(self) -> None:
        self.sent: list[Sent] = []
        self.api_calls: list[tuple[str, Any]] = []
        self.nicknames: dict[int, str] = {}
        self.group_names: dict[tuple[int, int], str] = {}
        self.ops: set[int] = set()
        self.group_admins: set[tuple[int, int]] = set()
        self.emoji_ok = True
        self.emoji_raises = False

    async def send(self, text: str, meta: MsgMeta) -> dict[str, Any]:
        text = trim(text)
        if not text:
            return {"status": "ok", "retcode": 0, "data": {"message_id": 0}}
        self.sent.append(Sent(meta.message_type, int(meta.group_id), int(meta.user_id), text))
        return {"status": "ok", "retcode": 0, "data": {"message_id": len(self.sent)}}

    async def call(self, action: str, payload: Any = None) -> Any:
        self.api_calls.append((action, payload))
        if action == "set_msg_emoji_like":
            if self.emoji_raises:
                raise RuntimeError("emoji API unavailable")
            if not self.emoji_ok:
                return {"status": "failed", "retcode": 1, "data": None}
            return {"status": "ok", "retcode": 0, "data": None}
        return {"status": "ok", "retcode": 0, "data": {}}

    async def get(self, action: str, payload: Any = None) -> Any:
        return await self.call(action, payload)

    async def get_username(self, user_id: int, group_id: int) -> str:
        uid = int(user_id)
        gid = int(group_id)
        if gid and (gid, uid) in self.group_names:
            return self.group_names[(gid, uid)]
        return self.nicknames.get(uid, "")

    async def display_name_in_group(self, meta: MsgMeta, user_id: int) -> str:
        name = await self.get_username(user_id, int(meta.group_id))
        if trim(name):
            return name
        return f"用户{int(user_id)}"

    def is_op(self, user_id: int) -> bool:
        # BotFacade.is_op is synchronous (only network-backed helpers are async).
        return int(user_id) in self.ops

    async def is_group_admin(self, group_id: int, user_id: int) -> bool:
        return (int(group_id), int(user_id)) in self.group_admins


class FixedRng:
    """Scripted RNG: ``randrange`` picks the first scripted index (default 0).

    ``shuffle`` is a no-op so NGgame rings follow ascending uid order.
    """

    def __init__(self, picks: list[int] | None = None) -> None:
        self.picks = list(picks) if picks is not None else []

    def randrange(self, stop: int) -> int:
        if self.picks:
            return self.picks.pop(0) % stop
        return 0

    def shuffle(self, sequence: list[Any]) -> None:
        return None


def make_ctx(tmp_path: Path, bot: FakeBot | None = None) -> SimpleNamespace:
    bot = bot or FakeBot()
    return SimpleNamespace(
        bot=bot,
        config_dir=tmp_path,
        data_dir=tmp_path,
        resource_dir=tmp_path,
        logger=NullLogger(),
    )


def take(bot: FakeBot) -> list[Sent]:
    items = list(bot.sent)
    bot.sent.clear()
    return items


def take_api(bot: FakeBot) -> list[tuple[str, Any]]:
    items = list(bot.api_calls)
    bot.api_calls.clear()
    return items


async def group(plugin: Any, text: str, *, uid: int, gid: int, mid: int = 1) -> None:
    meta = MsgMeta("group", uid, gid, mid)
    await plugin.on_message(Message(text=text, meta=meta), meta)


async def private(plugin: Any, text: str, *, uid: int, mid: int = 1) -> None:
    meta = MsgMeta("private", uid, 0, mid)
    await plugin.on_message(Message(text=text, meta=meta), meta)


# ---------------------------------------------------------------------------
# NGgame
# ---------------------------------------------------------------------------

NG_DETAIL_HELP = "\n".join(
    [
        "NG 游戏：",
        "*ng.help - 查看帮助",
        "*ng create - 创建房间",
        "*ng join - 加入房间",
        "*ng start - 分配目标并进入设置词阶段",
        "*ng go - 全员设置完成后开始游戏",
        "*ng guess <词> - 自检并出局",
        "*ng state | *ng quit [@用户] | *ng abort",
        "不要说挑战！想办法设局让群友不经意间说出量身设计的NG词吧~",
    ]
)


def make_ng(tmp_path: Path) -> tuple[Any, FakeBot, SimpleNamespace]:
    bot = FakeBot()
    ctx = make_ctx(tmp_path, bot)
    plugin = NG_PLUGIN(ctx)
    plugin.rng = FixedRng()
    # Group cards differ from private nicknames to prove which name each
    # message template uses.
    bot.nicknames.update({1: "甲昵称", 2: "乙昵称", 3: "丙昵称", 4: "丁昵称"})
    bot.group_names.update({(100, 1): "甲", (100, 2): "乙", (100, 3): "丙"})
    return plugin, bot, ctx


async def ng_start_two_player_init(plugin: Any, bot: FakeBot, gid: int = 100) -> None:
    await group(plugin, "*ng create", uid=1, gid=gid, mid=1)
    await group(plugin, "*ng join", uid=1, gid=gid, mid=2)
    await group(plugin, "*ng join", uid=2, gid=gid, mid=3)
    await group(plugin, "*ng start", uid=1, gid=gid, mid=4)
    take(bot)
    bot.api_calls.clear()


async def ng_finish_two_player_setup(
    plugin: Any, bot: FakeBot, gid: int = 100, word_for_2: str = "蜜桃", word_for_1: str = "雪梨"
) -> None:
    await ng_start_two_player_init(plugin, bot, gid)
    await private(plugin, word_for_2, uid=1, mid=10)  # 1 targets 2
    await private(plugin, word_for_1, uid=2, mid=11)  # 2 targets 1
    await group(plugin, "*ng go", uid=1, gid=gid, mid=12)
    take(bot)
    bot.api_calls.clear()


@pytest.mark.asyncio
async def test_nggame_full_game_flow_and_templates(tmp_path: Path):
    plugin, bot, _ = make_ng(tmp_path)
    gid = 100

    assert await plugin.help(None) == "NG 游戏：不要说挑战。帮助：*ng.help"

    await group(plugin, "*ng state", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "当前没有进行中的游戏。")]
    await group(plugin, "*ng abort", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "当前没有进行中的游戏。")]
    await group(plugin, "*ng guess x", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "当前没有房间，请先使用 *ng create。")]

    # create / join (both "*ng " and "*ng." forms)
    await group(plugin, "*ng create", uid=1, gid=gid, mid=10)
    assert take(bot) == [
        Sent("group", gid, 0, "房间已创建。使用 *ng join 加入，人齐后 *ng start 开始选词。")
    ]
    await group(plugin, "*ng create", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "已有游戏正在进行，可用 *ng state 查看状态。")]
    await group(plugin, "*ng start", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "拉上朋友一起玩吧！")]
    await group(plugin, "*ng join", uid=1, gid=gid)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            0,
            "甲 已加入，当前房间：1人 \n请添加Bot好友以便私聊设置 NG 词",
        )
    ]
    await group(plugin, "*ng.join", uid=2, gid=gid)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            0,
            "乙 已加入，当前房间：2人 \n请添加Bot好友以便私聊设置 NG 词",
        )
    ]
    await group(plugin, "*ng join", uid=2, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "你已经在本局游戏中了。")]
    await group(plugin, "*ng state", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "加入阶段：2 人。")]

    # start: sorted ring with the no-op FixedRng shuffle is 1 -> 2 -> 1.
    await group(plugin, "*ng start", uid=1, gid=gid, mid=11)
    assert take(bot) == [
        Sent("group", gid, 0, "目标已分配，请私聊机器人设置 NG 词。"),
        Sent("private", 0, 1, "请为 乙 设置 NG 词"),
        Sent("private", 0, 2, "请为 甲 设置 NG 词"),
    ]
    game = plugin._games[gid]
    assert game.get_state() == GameState.INIT
    assert game.get_vic(1) == 2 and game.get_vic(2) == 1
    assert plugin._init_group_by_user == {1: gid, 2: gid}

    # Private word setting: names in these confirmations come from the private
    # message metadata, so stranger nicknames are used, not group cards.
    await private(plugin, "苹果", uid=1, mid=12)
    assert take(bot) == [
        Sent("private", 0, 1, "已为 乙昵称 设置 NG 词：苹果"),
        Sent("group", gid, 0, "甲昵称 已设置 NG 词！（1/2）"),
    ]
    assert game.get_ng(2) == "苹果" and game.get_ng(1) == ""

    await group(plugin, "*ng state", uid=1, gid=gid)
    assert take(bot) == [
        Sent("group", gid, 0, "设置 NG 词阶段（1/2）"),
        Sent("private", 0, 1, "你的目标是 乙"),
    ]

    # The lazy list names the setter who has not set a word yet (here uid 2).
    await group(plugin, "*ng go", uid=2, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "乙 还没有设置 NG 词")]

    await private(plugin, "香蕉", uid=2, mid=13)
    assert take(bot) == [
        Sent("private", 0, 2, "已为 甲昵称 设置 NG 词：香蕉"),
        Sent("group", gid, 0, "乙昵称 已设置 NG 词！（2/2）"),
    ]

    # go -> work: group announcement then each player's private word list.
    await group(plugin, "*ng go", uid=1, gid=gid, mid=14)
    assert take(bot) == [
        Sent("group", gid, 0, "游戏开始！请查看私聊~"),
        Sent("private", 0, 1, "乙 -> 苹果"),
        Sent("private", 0, 2, "甲 -> 香蕉"),
    ]
    assert game.get_state() == GameState.WORK
    assert plugin._init_group_by_user == {}

    # state while playing: overall group status + personal info.
    await group(plugin, "*ng state", uid=1, gid=gid)
    assert take(bot) == [
        Sent("group", gid, 0, "甲: alive\n乙: alive"),
        Sent("private", 0, 1, "乙 -> 苹果"),
    ]
    await group(plugin, "*ng state", uid=2, gid=gid)
    assert take(bot) == [
        Sent("group", gid, 0, "甲: alive\n乙: alive"),
        Sent("private", 0, 2, "甲 -> 香蕉"),
    ]

    # Ordinary group message containing uid 2's NG word knocks them out and
    # ends the two-player game.
    await group(plugin, "我想吃苹果", uid=2, gid=gid, mid=20)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 20, "emoji_id": "128165"})]
    assert take(bot) == [
        Sent("group", gid, 0, "乙  Out！NG 词是 苹果"),
        Sent("group", gid, 0, "游戏结束！获胜者是 甲！"),
    ]
    assert game.get_state() == GameState.IDLE
    assert game.total_cnt() == 0
    assert plugin._init_group_by_user == {}

    await group(plugin, "*ng state", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "当前没有进行中的游戏。")]
    # abort on the existing (idle) game object still answers like C++.
    await group(plugin, "*ng abort", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "游戏已终止。")]

    # NGgame has no reloadable state: keep the base default and leave games alone.
    async def setup_join():
        await group(plugin, "*ng create", uid=1, gid=101)
        await group(plugin, "*ng join", uid=1, gid=101)
        take(bot)

    await setup_join()
    assert await plugin.reload_state(None) is False
    assert plugin._games[101].get_state() == GameState.JOIN
    assert plugin._games[101].total_cnt() == 1


@pytest.mark.asyncio
async def test_nggame_self_guess_reactions_success_failure_and_fallback(tmp_path: Path):
    plugin, bot, _ = make_ng(tmp_path)
    gid = 100

    # --- successful self-check with emoji fallback (emoji API says "failed")
    await ng_finish_two_player_setup(plugin, bot, gid)
    bot.emoji_ok = False
    await group(plugin, "*ng guess 雪梨", uid=1, gid=gid, mid=30)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 30, "emoji_id": "9989"})]
    assert take(bot) == [
        Sent("group", gid, 1, "[CQ:reply,id=30]自检成功"),
        Sent("group", gid, 0, "恭喜！你的 NG 词是 雪梨"),
        Sent("group", gid, 0, "游戏结束！获胜者是 甲！"),
    ]
    assert plugin._games[gid].get_state() == GameState.IDLE

    # --- failed self-check with a working reaction (no fallback text)
    bot.emoji_ok = True
    await ng_finish_two_player_setup(plugin, bot, gid)
    await group(plugin, "*ng guess 不对", uid=1, gid=gid, mid=31)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 31, "emoji_id": "12951"})]
    assert take(bot) == [
        Sent("group", gid, 0, "很遗憾，你的 NG 词是 雪梨\n下次加油！"),
        Sent("group", gid, 0, "游戏结束！获胜者是 乙！"),
    ]

    # --- failed self-check where the reaction call raises -> fallback reply
    bot.emoji_raises = True
    await ng_finish_two_player_setup(plugin, bot, gid)
    await group(plugin, "*ng guess 不对", uid=2, gid=gid, mid=32)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 32, "emoji_id": "12951"})]
    assert take(bot) == [
        Sent("group", gid, 2, "[CQ:reply,id=32]自检失败"),
        Sent("group", gid, 0, "很遗憾，你的 NG 词是 蜜桃\n下次加油！"),
        Sent("group", gid, 0, "游戏结束！获胜者是 甲！"),
    ]
    bot.emoji_raises = False

    # A guess command while the game is not in work does not crash or end it.
    await group(plugin, "*ng create", uid=1, gid=gid)
    await group(plugin, "*ng join", uid=1, gid=gid)
    await group(plugin, "*ng join", uid=2, gid=gid)
    await group(plugin, "*ng start", uid=1, gid=gid)
    take(bot)
    bot.api_calls.clear()
    await group(plugin, "*ng guess 随便", uid=1, gid=gid, mid=33)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 33, "emoji_id": "12951"})]
    assert take(bot) == [Sent("group", gid, 0, "很遗憾，你的 NG 词是 \n下次加油！")]
    assert plugin._games[gid].get_state() == GameState.INIT
    assert plugin._games[gid].ready_cnt() == 0


@pytest.mark.asyncio
async def test_nggame_at_expansion_and_work_emoji_fallback(tmp_path: Path):
    plugin, bot, _ = make_ng(tmp_path)
    gid = 100
    bot.group_names[(gid, 2)] = "果果"

    await ng_start_two_player_init(plugin, bot, gid)
    # uid 1 targets uid 2 (word "果果"), uid 2 targets uid 1 (word "葡萄").
    await private(plugin, "果果", uid=1, mid=10)
    await private(plugin, "葡萄", uid=2, mid=11)
    await group(plugin, "*ng go", uid=1, gid=gid, mid=12)
    take(bot)
    bot.api_calls.clear()

    # The raw CQ code does not contain "果果"; only the expanded @name does.
    bot.emoji_ok = False
    await group(plugin, "[CQ:at,qq=2] 在吗", uid=2, gid=gid, mid=41)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 41, "emoji_id": "128165"})]
    assert take(bot) == [
        Sent("group", gid, 2, "[CQ:reply,id=41]触发 NG 词"),
        Sent("group", gid, 0, "果果  Out！NG 词是 果果"),
        Sent("group", gid, 0, "游戏结束！获胜者是 甲！"),
    ]
    assert plugin._games[gid].get_state() == GameState.IDLE


@pytest.mark.asyncio
async def test_nggame_three_players_dead_display_and_winner(tmp_path: Path):
    plugin, bot, _ = make_ng(tmp_path)
    gid = 101
    bot.nicknames.update({1: "甲", 2: "乙", 3: "丙"})
    bot.group_names.update({(gid, 1): "甲", (gid, 2): "乙", (gid, 3): "丙"})

    await group(plugin, "*ng create", uid=1, gid=gid)
    for uid in (1, 2, 3):
        await group(plugin, "*ng join", uid=uid, gid=gid)
    await group(plugin, "*ng start", uid=1, gid=gid)
    take(bot)

    # FixedRng no-op shuffle over sorted [1, 2, 3]: 1->2, 2->3, 3->1.
    await private(plugin, "词二", uid=1)  # targets 2
    await private(plugin, "词三", uid=2)  # targets 3
    await private(plugin, "词一", uid=3)  # targets 1
    await group(plugin, "*ng go", uid=1, gid=gid)
    take(bot)
    bot.api_calls.clear()

    # uid 1 is knocked out; two survivors remain, so the game continues.
    await group(plugin, "词一", uid=1, gid=gid, mid=50)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 50, "emoji_id": "128165"})]
    assert take(bot) == [Sent("group", gid, 0, "甲  Out！NG 词是 词一")]
    game = plugin._games[gid]
    assert game.get_state() == GameState.WORK
    assert game.dead_cnt() == 1 and game.alive_cnt() == 2

    # overall shows eliminated players as "name -> word"; dead players remain in
    # the sorted map and in every private info list.
    await group(plugin, "*ng state", uid=2, gid=gid)
    assert take(bot) == [
        Sent("group", gid, 0, "甲 -> 词一\n乙: alive\n丙: alive"),
        Sent("private", 0, 2, "甲 -> 词一\n丙 -> 词三"),
    ]

    # A dead player's self-check fails (check_ng requires alive), lose() is a
    # no-op, and the game keeps running.
    await group(plugin, "*ng guess 词一", uid=1, gid=gid, mid=51)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 51, "emoji_id": "12951"})]
    assert take(bot) == [Sent("group", gid, 0, "很遗憾，你的 NG 词是 词一\n下次加油！")]
    assert game.alive_cnt() == 2 and game.get_state() == GameState.WORK

    # uid 2 says their own NG word -> only uid 3 remains -> game over.
    await group(plugin, "词二来啦", uid=2, gid=gid, mid=52)
    assert take(bot) == [
        Sent("group", gid, 0, "乙  Out！NG 词是 词二"),
        Sent("group", gid, 0, "游戏结束！获胜者是 丙！"),
    ]
    assert game.get_state() == GameState.IDLE


@pytest.mark.asyncio
async def test_nggame_quit_with_at_splices_ring_and_can_end_game(tmp_path: Path):
    plugin, bot, _ = make_ng(tmp_path)
    gid = 102
    bot.nicknames.update({1: "甲", 2: "乙", 3: "丙"})
    bot.group_names.update({(gid, 1): "甲", (gid, 2): "乙", (gid, 3): "丙"})

    await group(plugin, "*ng create", uid=1, gid=gid)
    for uid in (1, 2, 3):
        await group(plugin, "*ng join", uid=uid, gid=gid)
    await group(plugin, "*ng start", uid=1, gid=gid)
    take(bot)

    await private(plugin, "W2", uid=1)  # targets 2
    await private(plugin, "W3", uid=2)  # targets 3
    await private(plugin, "W1", uid=3)  # targets 1
    take(bot)
    game = plugin._games[gid]

    # uid 1 removes uid 2 via @ mention: 1 -> 3, 3 -> 1 and 3 inherits W2.
    await group(plugin, "*ng quit [CQ:at,qq=2]", uid=1, gid=gid, mid=60)
    assert take(bot) == [Sent("group", gid, 0, "乙 已退出游戏。")]
    assert game.get_players() == [1, 3]
    assert game.get_vic(1) == 3 and game.get_vic(3) == 1
    assert game.get_ng(1) == "W1" and game.get_ng(3) == "W2"
    assert plugin._init_group_by_user == {1: gid, 3: gid}

    # Both remaining players already have words after the splice.
    await group(plugin, "*ng go", uid=1, gid=gid)
    assert trim(take(bot)[0].text) == "游戏开始！请查看私聊~"
    assert game.get_state() == GameState.WORK

    # Quitting in work with two players left ends the game; the survivor wins.
    await group(plugin, "*ng quit", uid=1, gid=gid, mid=61)
    assert take(bot) == [
        Sent("group", gid, 0, "甲 已退出游戏。"),
        Sent("group", gid, 0, "游戏结束！获胜者是 丙！"),
    ]
    assert game.get_state() == GameState.IDLE

    # Idle game object still answers quit with "not in game".
    await group(plugin, "*ng quit", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "目标不在当前游戏中。")]


@pytest.mark.asyncio
async def test_nggame_single_survivor_after_quit_is_robust(tmp_path: Path):
    plugin, bot, _ = make_ng(tmp_path)
    gid = 400
    bot.group_names.update({(gid, 1): "甲", (gid, 2): "乙"})

    await ng_start_two_player_init(plugin, bot, gid)
    # Quit during the word-setting phase: remaining player targets themself.
    await group(plugin, "*ng quit", uid=2, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "乙 已退出游戏。")]
    game = plugin._games[gid]
    assert game.get_players() == [1] and game.get_vic(1) == 1
    assert plugin._init_group_by_user == {1: gid}

    # Private messages from non-players are ignored at every phase.
    await private(plugin, "捣乱", uid=9)
    assert take(bot) == []
    assert game.get_ng(1) == ""

    await private(plugin, "独自", uid=1)
    assert take(bot) == [
        Sent("private", 0, 1, "已为 甲昵称 设置 NG 词：独自"),
        Sent("group", gid, 0, "甲昵称 已设置 NG 词！（1/1）"),
    ]

    # go with one player: the private info list is empty and must not crash or
    # send anything.
    await group(plugin, "*ng go", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "游戏开始！请查看私聊~")]
    assert game.get_state() == GameState.WORK
    await group(plugin, "*ng state", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "甲: alive")]

    # The sole player trips their own word -> alive count 0 -> winner uid 0
    # falls back to its display name, like the reference implementation.
    await group(plugin, "我要独自玩", uid=1, gid=gid, mid=70)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 70, "emoji_id": "128165"})]
    assert take(bot) == [
        Sent("group", gid, 0, "甲  Out！NG 词是 独自"),
        Sent("group", gid, 0, "游戏结束！获胜者是 用户0！"),
    ]
    assert game.get_state() == GameState.IDLE

    # Private messages during JOIN/IDLE (outside INIT) are ignored: only the
    # init-phase index routes private messages to a game.
    await group(plugin, "*ng create", uid=1, gid=gid)
    await group(plugin, "*ng join", uid=1, gid=gid)
    await group(plugin, "*ng join", uid=2, gid=gid)
    take(bot)
    assert plugin._init_group_by_user == {}
    await private(plugin, "阶段外", uid=1)
    assert take(bot) == []
    assert plugin._games[gid].get_state() == GameState.JOIN
    assert plugin._games[gid].ready_cnt() == 0


@pytest.mark.asyncio
async def test_nggame_errors_help_aliases_and_fallback_names(tmp_path: Path):
    plugin, bot, _ = make_ng(tmp_path)
    gid = 200

    for cmd in ("*ng go", "*ng start", "*ng join", "*ng quit", "*ng guess x"):
        await group(plugin, cmd, uid=1, gid=gid)
        assert take(bot) == [Sent("group", gid, 0, "当前没有房间，请先使用 *ng create。")]

    await group(plugin, "*ng create", uid=5, gid=gid)
    assert take(bot) == [
        Sent("group", gid, 0, "房间已创建。使用 *ng join 加入，人齐后 *ng start 开始选词。")
    ]
    await group(plugin, "*ng go", uid=5, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "*ng go 只能在设置好 NG 词后使用。")]
    await group(plugin, "*ng start", uid=5, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "拉上朋友一起玩吧！")]
    await group(plugin, "*ng join", uid=5, gid=gid)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            0,
            "用户5 已加入，当前房间：1人 \n请添加Bot好友以便私聊设置 NG 词",
        )
    ]

    for alias in ("*ng help", "*ng.help", "*ng..help"):
        await group(plugin, alias, uid=5, gid=gid)
        assert take(bot) == [Sent("group", gid, 0, NG_DETAIL_HELP)]

    await group(plugin, "*ng gues", uid=5, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "未知命令，请使用 *ng.help 查看帮助。")]
    await group(plugin, "*ng", uid=5, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "未知命令，请使用 *ng.help 查看帮助。")]

    # abort clears the existing game; create is allowed again afterwards.
    await group(plugin, "*ng abort", uid=5, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "游戏已终止。")]
    await group(plugin, "*ng state", uid=5, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "当前没有进行中的游戏。")]
    await group(plugin, "*ng create", uid=5, gid=gid)
    assert take(bot) == [
        Sent("group", gid, 0, "房间已创建。使用 *ng join 加入，人齐后 *ng start 开始选词。")
    ]
    await group(plugin, "*ng abort", uid=5, gid=gid)  # abort during JOIN
    assert take(bot) == [Sent("group", gid, 0, "游戏已终止。")]

    # Inside INIT: join/start/guess have phase-specific answers.
    await group(plugin, "*ng create", uid=1, gid=100)
    await group(plugin, "*ng join", uid=1, gid=100)
    await group(plugin, "*ng join", uid=2, gid=100)
    await group(plugin, "*ng start", uid=1, gid=100)
    take(bot)
    await group(plugin, "*ng join", uid=3, gid=100)
    assert take(bot) == [Sent("group", 100, 0, "当前阶段无法加入，请等待本局结束。")]
    await group(plugin, "*ng start", uid=1, gid=100)
    assert take(bot) == [Sent("group", 100, 0, "*ng start 只能在创建并加入阶段使用。")]


# ---------------------------------------------------------------------------
# guessletter
# ---------------------------------------------------------------------------

GL_DETAIL_HELP = "\n".join(
    [
        "蔚蓝开字母",
        "*kai.help: 查看本帮助",
        "*kai create: 创建房间",
        "*kai go: 直接开始自由模式（无需加入）",
        "*kai quit: 退出房间",
        "*kai count N: 设置题目数量",
        "*kai range pinyin|english|mixed: 设置题型",
        "*kai scope <name>: 切换到指定合集（如 StrawberryJam）",
        "*kai scopes: 查看可用合集",
        "*kai start: 开始游戏",
        "*kai open <letter>: 开字母",
        "*kai guess <row> <answer>: 抢答某一题",
        "*kai score: 查看本局积分榜",
        "*kai status: 查看题板",
        "*kai abort: 终止游戏",
        "*kai reveal <row>: 揭露某一题",
    ]
)

BANK: dict[str, Any] = {
    "entries": [
        {
            "scope": "StrawberryJam",
            "cn_name": "草莓酱",
            "en_name": "Strawberry Jam",
            "pinyin_key": "cmj",
            "english_key": "sjam",
            "aliases": ["草莓", "CaoMeiJiang", "Strawberry"],
        },
        {
            "scope": "Celeste",
            "cn_name": "塞莱斯特",
            "en_name": "Celeste",
            "pinyin_key": "sls",
            "english_key": "celeste",
            "aliases": ["蔚蓝", "SLS"],
        },
        {
            "scope": "Celeste",
            "cn_name": "旧城区",
            "en_name": "Old Site",
            "pinyin_key": "jqc",
            "english_key": "oldsite",
            "aliases": [],
        },
        {
            "scope": "OtherPack",
            "cn_name": "示例地图",
            "en_name": "Example Map",
            "pinyin_key": "sldt",
            "english_key": "emap",
            "aliases": ["示例", "emap"],
        },
    ]
}


def write_bank(directory: Path, data: Any = BANK) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "letterbank.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )


def make_gl(directory: Path, *, bank: Any = BANK) -> tuple[Any, FakeBot, SimpleNamespace]:
    if bank is not None:
        write_bank(directory, bank)
    bot = FakeBot()
    ctx = make_ctx(directory, bot)
    plugin = GL_PLUGIN(ctx)
    plugin.rng = FixedRng()
    return plugin, bot, ctx


def name_map(gid: int, users: dict[int, str]) -> dict[tuple[int, int], str]:
    return {(gid, uid): name for uid, name in users.items()}


@pytest.mark.asyncio
async def test_guessletter_help_session_and_prefix_aliases(tmp_path: Path):
    plugin, bot, _ = make_gl(tmp_path)
    gid = 500
    assert [entry.cn_name for entry in plugin.bank] == [
        "草莓酱",
        "塞莱斯特",
        "旧城区",
        "示例地图",
    ]
    assert await plugin.help(None) == "蔚蓝开字母：轮流开字母并抢答地图名。帮助：*kai.help"

    for index, text in enumerate(
        ("*kai", "*kai help", "*kai.help", "*ba help", "*开字母帮助", "*kai 帮助"), start=1
    ):
        await group(plugin, text, uid=1, gid=gid, mid=index)
        assert take(bot) == [Sent("group", gid, 1, GL_DETAIL_HELP)]

    # Any recognized prefix creates a session first, even for help.
    session = plugin.sessions[gid]
    assert session.host == 1 and session.players == [1]
    assert session.question_count == 5
    assert session.range == "pinyin" and session.scope == "StrawberryJam"

    # Unknown bodies are silently ignored but still keep/create the session.
    await group(plugin, "*kai bogus", uid=2, gid=gid)
    assert take(bot) == []
    assert plugin.sessions[gid].players == [1]
    # Non-command messages and private messages create nothing and send nothing.
    await group(plugin, "hello *kai help", uid=2, gid=gid)
    await private(plugin, "*kai help", uid=2)
    assert take(bot) == []
    assert plugin.sessions[gid].players == [1]


@pytest.mark.asyncio
async def test_guessletter_normal_mode_full_flow(tmp_path: Path):
    plugin, bot, _ = make_gl(tmp_path)
    gid = 600
    bot.group_names.update(name_map(gid, {1: "甲", 2: "乙", 3: "丙", 4: "丁"}))

    await group(plugin, "*kai create", uid=1, gid=gid, mid=1)
    assert take(bot) == [
        Sent("group", gid, 1, "已创建房间，发送 *kai join 加入。"),
        Sent(
            "group",
            gid,
            1,
            "题板(0)\n题型: pinyin | 合集: StrawberryJam\n玩家: 甲",
        ),
    ]

    # join via English, "*ba", "*开字母" and Chinese aliases -> emoji only.
    for uid, text, mid in (
        (1, "*kai join", 2),
        (2, "*ba 加入", 3),
        (3, "*开字母 join", 4),
        (4, "*kai 加入", 5),
    ):
        await group(plugin, text, uid=uid, gid=gid, mid=mid)
        assert take(bot) == []
    assert take_api(bot) == [
        ("set_msg_emoji_like", {"message_id": 2, "emoji_id": "9989"}),
        ("set_msg_emoji_like", {"message_id": 3, "emoji_id": "9989"}),
        ("set_msg_emoji_like", {"message_id": 4, "emoji_id": "9989"}),
        ("set_msg_emoji_like", {"message_id": 5, "emoji_id": "9989"}),
    ]
    assert plugin.sessions[gid].players == [1, 2, 3, 4]

    for text, reply, uid in (
        ("*kai count 2", "题目数量已设置为 2", 1),
        ("*kai 数量 2", "题目数量已设置为 2", 1),
        ("*kai range mixed", "题型已设置为: mixed", 1),
        ("*kai scope Celeste", "已切换到合集范围: Celeste", 1),
        ("*kai scopes", "可用合集(3): Celeste, OtherPack, StrawberryJam", 1),
        (
            "*kai status",
            "当前未开始。\n题板(0)\n题型: mixed | 合集: Celeste\n玩家: 甲,乙,丙,丁",
            1,
        ),
    ):
        await group(plugin, text, uid=uid, gid=gid)
        assert take(bot) == [Sent("group", gid, uid, reply)]

    # Pool for mixed/Celeste: 塞莱斯特(sls), Celeste(celeste), 旧城区(jqc), Old Site(oldsite).
    # FixedRng always picks index 0 of the remaining list.
    board_initial = "\n".join(
        [
            "题板(2)",
            "题型: mixed | 合集: Celeste",
            "1. _ _ _",
            "2. _ _ _ _ _ _ _",
            "当前轮到: [CQ:at,qq=1]（甲）",
            "当前已开字母: （无）",
        ]
    )
    await group(plugin, "*kai start", uid=1, gid=gid, mid=10)
    assert take(bot) == [
        Sent("group", gid, 1, "游戏开始：轮流开字母，任意玩家可抢答。"),
        Sent("group", gid, 1, board_initial),
    ]
    session = plugin.sessions[gid]
    assert [q.answer for q in session.questions] == ["塞莱斯特", "Celeste"]
    assert [q.key for q in session.questions] == ["sls", "celeste"]
    assert session.started and not session.free_mode and session.round_idx == 0

    # Out-of-turn opening is rejected.
    await group(plugin, "*kai open c", uid=2, gid=gid, mid=11)
    assert take(bot) == [Sent("group", gid, 2, "当前应由 [CQ:at,qq=1] 开字母。")]
    assert session.round_idx == 0 and session.opened_letters == set()

    # uid 1 opens C (case-insensitive); turn moves to uid 2.
    await group(plugin, "*kai open C", uid=1, gid=gid, mid=12)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            1,
            "\n".join(
                [
                    "已开出该字母（全题同步）",
                    "题板(2)",
                    "题型: mixed | 合集: Celeste",
                    "1. _ _ _",
                    "2. c _ _ _ _ _ _",
                    "当前轮到: [CQ:at,qq=2]（乙）",
                    "当前已开字母: c",
                ]
            ),
        )
    ]
    assert session.round_idx == 1 and session.opened_letters == {"c"}

    # uid 2 opens l; turn moves to uid 3.
    await group(plugin, "*kai open l", uid=2, gid=gid, mid=13)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            2,
            "\n".join(
                [
                    "已开出该字母（全题同步）",
                    "题板(2)",
                    "题型: mixed | 合集: Celeste",
                    "1. _ l _",
                    "2. c _ l _ _ _ _",
                    "当前轮到: [CQ:at,qq=3]（丙）",
                    "当前已开字母: c,l",
                ]
            ),
        )
    ]
    assert session.round_idx == 2

    # Opening a missing letter still consumes the turn and reports the miss.
    await group(plugin, "*kai open z", uid=3, gid=gid, mid=14)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            3,
            "\n".join(
                [
                    "该字母不存在或已全部打开",
                    "题板(2)",
                    "题型: mixed | 合集: Celeste",
                    "1. _ l _",
                    "2. c _ l _ _ _ _",
                    "当前轮到: [CQ:at,qq=4]（丁）",
                    "当前已开字母: c,l,z",
                ]
            ),
        )
    ]
    assert session.round_idx == 3

    # Chinese "开 " prefix strips two *characters* (the C++ byte-slice bug is fixed).
    await group(plugin, "*开字母 开 e", uid=4, gid=gid, mid=15)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            4,
            "\n".join(
                [
                    "已开出该字母（全题同步）",
                    "题板(2)",
                    "题型: mixed | 合集: Celeste",
                    "1. _ l _",
                    "2. c e l e _ _ e",
                    "当前轮到: [CQ:at,qq=1]（甲）",
                    "当前已开字母: c,e,l,z",
                ]
            ),
        )
    ]
    assert session.round_idx == 0 and session.opened_letters == {"c", "e", "l", "z"}

    # Non-players cannot guess in normal mode.
    await group(plugin, "*kai guess 1 塞莱斯特", uid=9, gid=gid, mid=19)
    assert take(bot) == [Sent("group", gid, 9, "普通模式下需先加入游戏（*kai join）后才能猜题。")]

    # Chinese "猜 " prefix + alias "蔚蓝" solves row 1; turn is unchanged.
    await group(plugin, "*kai 猜 1 蔚蓝", uid=2, gid=gid, mid=20)
    assert take(bot) == [
        Sent("group", gid, 2, "回答正确！第 1 题答案：塞莱斯特"),
        Sent(
            "group",
            gid,
            2,
            "\n".join(
                [
                    "题板(2)",
                    "题型: mixed | 合集: Celeste",
                    "1. s l s",
                    "[乙]: 塞莱斯特",
                    "2. c e l e _ _ e",
                    "当前轮到: [CQ:at,qq=1]（甲）",
                    "当前已开字母: c,e,l,z",
                ]
            ),
        ),
    ]
    assert session.scores == {2: 1} and session.round_idx == 0

    # Wrong guess: emoji reaction failure falls back to a CQ reply, then board.
    board_before_last = "\n".join(
        [
            "题板(2)",
            "题型: mixed | 合集: Celeste",
            "1. s l s",
            "[乙]: 塞莱斯特",
            "2. c e l e _ _ e",
            "当前轮到: [CQ:at,qq=1]（甲）",
            "当前已开字母: c,e,l,z",
        ]
    )
    bot.emoji_ok = False
    await group(plugin, "*kai guess 2 wrong", uid=3, gid=gid, mid=21)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 21, "emoji_id": "424"})]
    assert take(bot) == [
        Sent("group", gid, 3, "[CQ:reply,id=21]回答错误。"),
        Sent("group", gid, 3, board_before_last),
    ]
    bot.emoji_ok = True

    # Normalized answer: case, surrounding spaces and punctuation are ignored.
    await group(plugin, "*kai guess 2  CELESTE!! ", uid=4, gid=gid, mid=22)
    assert [item.text for item in take(bot)] == [
        "回答正确！第 2 题答案：Celeste",
        "积分榜：\n1. 乙 - 1\n2. 丁 - 1",
        "全部题目已猜完，游戏结束。",
    ]
    assert gid not in plugin.sessions

    # A fresh session after the game starts from the defaults again.
    await group(plugin, "*kai status", uid=2, gid=gid)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            2,
            "当前未开始。\n题板(0)\n题型: pinyin | 合集: StrawberryJam\n玩家: 乙",
        )
    ]


@pytest.mark.asyncio
async def test_guessletter_free_mode_cooldown_and_normalized_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    plugin, bot, _ = make_gl(tmp_path)
    gid = 700
    bot.group_names.update(name_map(gid, {1: "甲", 5: "戊", 6: "己"}))
    clock = [1000.0]
    monkeypatch.setattr(guessletter_module, "_monotonic", lambda: clock[0])

    board_go = "\n".join(
        [
            "题板(1)",
            "题型: pinyin | 合集: StrawberryJam",
            "1. _ _ _",
            "自由模式进行中",
            "当前已开字母: （无）",
        ]
    )
    await group(plugin, "*kai go", uid=1, gid=gid, mid=1)
    assert take(bot) == [
        Sent("group", gid, 1, "自由模式开始：无需加入，任何成员都可开字母或猜题。"),
        Sent("group", gid, 1, board_go),
    ]
    session = plugin.sessions[gid]
    assert session.started and session.free_mode
    assert session.players == [] and [q.key for q in session.questions] == ["cmj"]

    # Any group member (not only the host) may open in free mode.
    await group(plugin, "*kai open c", uid=5, gid=gid, mid=2)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            5,
            "\n".join(
                [
                    "已开出该字母（全题同步）",
                    "题板(1)",
                    "题型: pinyin | 合集: StrawberryJam",
                    "1. c _ _",
                    "自由模式进行中",
                    "当前已开字母: c",
                ]
            ),
        )
    ]
    assert session.last_open_at == {5: 1000.0}

    # 10 seconds later the same user is rate-limited; reaction failure falls
    # back to a reply and nothing else is sent.
    clock[0] = 1010.0
    bot.emoji_ok = False
    await group(plugin, "*kai open m", uid=5, gid=gid, mid=3)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 3, "emoji_id": "424"})]
    assert take(bot) == [Sent("group", gid, 5, "[CQ:reply,id=3]开字母太快了，请稍后再试。")]
    assert session.last_open_at == {5: 1000.0}
    assert session.questions[0].shown == list("c__")
    bot.emoji_ok = True

    # Exactly 30 seconds later the cooldown has expired.
    clock[0] = 1030.0
    await group(plugin, "*kai open m", uid=5, gid=gid, mid=4)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            5,
            "\n".join(
                [
                    "已开出该字母（全题同步）",
                    "题板(1)",
                    "题型: pinyin | 合集: StrawberryJam",
                    "1. c m _",
                    "自由模式进行中",
                    "当前已开字母: c,m",
                ]
            ),
        )
    ]
    assert session.last_open_at[5] == 1030.0 and session.opened_letters == {"c", "m"}

    # Another member has an independent cooldown.
    clock[0] = 1031.0
    await group(plugin, "*kai open J", uid=6, gid=gid, mid=5)
    assert take(bot)[0].text.splitlines()[0] == "已开出该字母（全题同步）"
    assert session.questions[0].shown == list("cmj")
    assert session.opened_letters == {"c", "j", "m"}

    # Guessing has no cooldown and accepts the normalized English name.
    clock[0] = 1031.5
    await group(plugin, "*kai guess 1 strawberry-jam!!!", uid=5, gid=gid, mid=6)
    assert [item.text for item in take(bot)] == [
        "回答正确！第 1 题答案：草莓酱",
        "积分榜：\n1. 戊 - 1",
        "全部题目已猜完，游戏结束。",
    ]
    assert gid not in plugin.sessions

    # A second free-mode round: reaction call raising also triggers fallback,
    # then the Chinese alias "草莓" solves the only question.
    gid2 = 701
    bot.group_names.update(name_map(gid2, {1: "甲", 6: "己"}))
    await group(plugin, "*kai go", uid=1, gid=gid2, mid=7)
    take(bot)
    bot.emoji_raises = True
    await group(plugin, "*kai guess 1 不对", uid=6, gid=gid2, mid=8)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 8, "emoji_id": "424"})]
    items = take(bot)
    assert items[0] == Sent("group", gid2, 6, "[CQ:reply,id=8]回答错误。")
    assert items[1].text.startswith("题板(1)\n题型: pinyin | 合集: StrawberryJam")
    bot.emoji_raises = False
    await group(plugin, "*kai 猜 1 草莓", uid=6, gid=gid2, mid=9)
    assert [item.text for item in take(bot)] == [
        "回答正确！第 1 题答案：草莓酱",
        "积分榜：\n1. 己 - 1",
        "全部题目已猜完，游戏结束。",
    ]
    assert gid2 not in plugin.sessions


@pytest.mark.asyncio
async def test_guessletter_config_commands_errors_and_quit(tmp_path: Path):
    plugin, bot, _ = make_gl(tmp_path)
    gid = 800
    bot.group_names.update(name_map(gid, {1: "甲", 2: "乙", 3: "丙"}))

    # count parsing follows my_string2int64 quirks and clamps to [1, 30]
    for text, expected in (
        ("*kai count abc", 1),
        ("*kai count 0", 1),
        ("*kai count -3", 1),
        ("*kai count 31", 30),
        ("*kai count 5x", 5),
        ("*kai 数量 7", 7),
    ):
        await group(plugin, text, uid=1, gid=gid)
        assert take(bot) == [Sent("group", gid, 1, f"题目数量已设置为 {expected}")]
        assert plugin.sessions[gid].question_count == expected

    # range values and aliases
    for text, reply in (
        ("*kai range Foo", "范围仅支持: pinyin|english|mixed"),
        ("*kai range ENGLISH", "题型已设置为: english"),
        ("*kai 范围 拼音", "题型已设置为: pinyin"),
        ("*kai 范围 英文", "题型已设置为: english"),
        ("*kai 范围 混合", "题型已设置为: mixed"),
        ("*kai range 混合", "题型已设置为: mixed"),
        ("*kai range 拼音", "题型已设置为: pinyin"),
    ):
        await group(plugin, text, uid=1, gid=gid)
        assert take(bot) == [Sent("group", gid, 1, reply)]

    # scope commands preserve the given casing; all / * disable the filter
    for text, reply in (
        ("*kai scope CeLeStE", "已切换到合集范围: CeLeStE"),
        ("*kai scope all", "已取消合集限制。"),
        ("*kai scope *", "已取消合集限制。"),
        ("*kai scopes", "可用合集(3): Celeste, OtherPack, StrawberryJam"),
        ("*kai score", "积分榜：暂无积分"),
        ("*kai rank", "积分榜：暂无积分"),
        ("*kai 积分榜", "积分榜：暂无积分"),
    ):
        await group(plugin, text, uid=1, gid=gid)
        assert take(bot) == [Sent("group", gid, 1, reply)]

    # Commands without their required trailing space are unknown and silent.
    for text in ("*kai count", "*kai range", "*kai scope", "*kai open", "*kai guess"):
        await group(plugin, text, uid=1, gid=gid)
        assert take(bot) == []

    # Configure a small normal-mode game and start it.
    for text in ("*kai count 2", "*kai scope Celeste", "*kai range mixed"):
        await group(plugin, text, uid=1, gid=gid)
    take(bot)
    await group(plugin, "*kai join", uid=2, gid=gid)
    take(bot)
    take_api(bot)
    await group(plugin, "*kai start", uid=1, gid=gid, mid=20)
    assert take(bot)[0] == Sent("group", gid, 1, "游戏开始：轮流开字母，任意玩家可抢答。")
    assert gid in plugin.sessions and plugin.sessions[gid].started

    # All mutations are rejected once started.
    for text, reply in (
        ("*kai create", "已有进行中的对局，请先结束当前对局。"),
        ("*kai go", "已有进行中的对局，请先结束当前对局。"),
        ("*kai join", "游戏已开始，不能加入。"),
        ("*kai count 3", "游戏已开始，不能修改题目数量。"),
        ("*kai range pinyin", "游戏已开始，不能修改范围。"),
        ("*kai scope all", "游戏已开始，不能修改范围。"),
        ("*kai start", "游戏已经开始。"),
    ):
        await group(plugin, text, uid=3, gid=gid)
        assert take(bot) == [Sent("group", gid, 3, reply)]

    await group(plugin, "*kai reveal 0", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "题号无效。")]
    await group(plugin, "*kai reveal abc", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "题号无效。")]
    await group(plugin, "*kai reveal 99", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "题号无效。")]
    await group(plugin, "*kai guess 1", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "用法: *kai guess <row> <answer>")]
    await group(plugin, "*kai guess x 塞莱斯特", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "用法: *kai guess <row> <answer>")]
    await group(plugin, "*kai guess 99 塞莱斯特", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "用法: *kai guess <row> <answer>")]

    # A valid guess solves, repeating it reports "already solved".
    await group(plugin, "*kai guess 1 塞莱斯特", uid=1, gid=gid, mid=21)
    assert take(bot)[0] == Sent("group", gid, 1, "回答正确！第 1 题答案：塞莱斯特")
    await group(plugin, "*kai guess 1 塞莱斯特", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "该题已解。")]

    # Host aborts; session disappears.
    await group(plugin, "*kai abort", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "游戏已终止。")]
    assert gid not in plugin.sessions

    # quit: non-players are ignored; empty room is closed.
    gid2 = 801
    bot.group_names.update(name_map(gid2, {1: "甲", 2: "乙", 3: "丙"}))
    await group(plugin, "*kai create", uid=1, gid=gid2)
    await group(plugin, "*kai join", uid=2, gid=gid2)
    take(bot)
    take_api(bot)
    await group(plugin, "*kai quit", uid=3, gid=gid2)
    assert take(bot) == [] and plugin.sessions[gid2].players == [1, 2]
    await group(plugin, "*kai quit", uid=1, gid=gid2)
    assert take(bot) == [Sent("group", gid2, 1, "已退出当前房间。")]
    assert plugin.sessions[gid2].players == [2]
    await group(plugin, "*开字母 退出", uid=2, gid=gid2)
    assert take(bot) == [Sent("group", gid2, 2, "所有玩家已退出，房间已关闭。")]
    assert gid2 not in plugin.sessions


@pytest.mark.asyncio
async def test_guessletter_empty_bank_is_handled_gracefully(tmp_path: Path):
    directory = tmp_path / "nobank"
    directory.mkdir()
    plugin, bot, ctx = make_gl(directory, bank=None)
    assert plugin.bank == []
    gid = 850

    await group(plugin, "*kai scopes", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "当前题库没有合集字段。")]
    await group(plugin, "*kai score", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "积分榜：暂无积分")]

    await group(plugin, "*kai start", uid=1, gid=gid)
    error = "题库为空，请编辑: config/features/guessletter/letterbank.json"
    assert take(bot) == [Sent("group", gid, 1, error)]
    session = plugin.sessions[gid]
    assert not session.started and session.questions == [] and session.players == [1]

    # go clears the player list before question building; a failed go leaves
    # the session unstarted with no players (status therefore has no 玩家 line).
    await group(plugin, "*kai go", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, error)]
    assert not session.started and session.questions == [] and session.players == []
    await group(plugin, "*kai status", uid=1, gid=gid)
    assert take(bot) == [
        Sent(
            "group",
            gid,
            1,
            "当前未开始。\n题板(0)\n题型: pinyin | 合集: StrawberryJam",
        )
    ]

    assert await plugin.reload_state(None) is False
    assert plugin.sessions == {}


@pytest.mark.asyncio
async def test_guessletter_reveal_and_abort_authorization(tmp_path: Path):
    plugin, bot, _ = make_gl(tmp_path)
    gid = 900
    bot.group_names.update(name_map(gid, {1: "甲", 2: "乙", 3: "丙"}))

    async def prepare() -> Any:
        for text in ("*kai create",):
            await group(plugin, text, uid=1, gid=gid)
        await group(plugin, "*kai join", uid=1, gid=gid)
        await group(plugin, "*kai join", uid=2, gid=gid)
        for text in ("*kai count 2", "*kai scope Celeste", "*kai range mixed", "*kai start"):
            await group(plugin, text, uid=1, gid=gid)
        take(bot)
        take_api(bot)
        return plugin.sessions[gid]

    # Before start, even the host's reveal is silently ignored.
    await group(plugin, "*kai create", uid=1, gid=gid)
    await group(plugin, "*kai join", uid=1, gid=gid)
    await group(plugin, "*kai join", uid=2, gid=gid)
    take(bot)
    await group(plugin, "*kai reveal 1", uid=1, gid=gid)
    assert take(bot) == []
    await group(plugin, "*kai abort", uid=1, gid=gid)
    take(bot)

    session = await prepare()
    assert [q.answer for q in session.questions] == ["塞莱斯特", "Celeste"]

    # A non-host player and a random member cannot abort or reveal.
    for uid in (2, 3):
        await group(plugin, "*kai abort", uid=uid, gid=gid)
        await group(plugin, "*kai reveal 1", uid=uid, gid=gid)
        await group(plugin, "*kai reveal 9", uid=uid, gid=gid)
        assert take(bot) == []
        assert plugin.sessions.get(gid) is session
        assert not session.questions[0].solved

    # A group administrator (role admin/owner, not the host) may reveal.
    bot.group_admins.add((gid, 3))
    await group(plugin, "*kai reveal 1", uid=3, gid=gid, mid=30)
    board = "\n".join(
        [
            "题板(2)",
            "题型: mixed | 合集: Celeste",
            "1. s l s",
            "[系统]: 塞莱斯特",
            "2. _ _ _ _ _ _ _",
            "当前轮到: [CQ:at,qq=1]（甲）",
            "当前已开字母: （无）",
        ]
    )
    assert take(bot) == [
        Sent("group", gid, 3, "揭露第 1 题：塞莱斯特"),
        Sent("group", gid, 3, board),
    ]
    assert session.questions[0].solved and session.questions[0].solved_by == 0
    assert session.questions[0].shown == list("sls")
    assert session.scores == {}

    # Revealing the final question shows the (empty) scoreboard and ends.
    await group(plugin, "*kai reveal 2", uid=3, gid=gid)
    assert take(bot) == [
        Sent("group", gid, 3, "揭露第 2 题：Celeste"),
        Sent("group", gid, 3, "积分榜：暂无积分"),
        Sent("group", gid, 3, "所有题目已结束。"),
    ]
    assert gid not in plugin.sessions
    bot.group_admins.discard((gid, 3))

    # The host may abort.
    await prepare()
    await group(plugin, "*kai abort", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "游戏已终止。")]
    assert gid not in plugin.sessions

    # Bot operators may abort too, even when they are not players.
    await prepare()
    bot.ops.add(99)
    await group(plugin, "*kai abort", uid=99, gid=gid)
    assert take(bot) == [Sent("group", gid, 99, "游戏已终止。")]
    assert gid not in plugin.sessions


@pytest.mark.asyncio
async def test_guessletter_reload_bank_validation_and_entry_filtering(tmp_path: Path):
    directory = tmp_path / "bankdir"
    directory.mkdir()
    bot = FakeBot()
    ctx = make_ctx(directory, bot)
    plugin = GL_PLUGIN(ctx)
    plugin.rng = FixedRng()
    gid = 950

    # Missing file: no bank, no crash, reload returns False.
    assert plugin.bank == []
    assert await plugin.reload_state(None) is False

    # Invalid JSON / invalid UTF-8 / wrong top-level shape: graceful failure.
    (directory / "letterbank.json").write_text("{ not json", encoding="utf-8")
    assert await plugin.reload_state(None) is False
    assert plugin.bank == []
    assert ctx.logger.warnings
    (directory / "letterbank.json").write_bytes(b"\xff\xfe\x00broken")
    assert await plugin.reload_state(None) is False
    (directory / "letterbank.json").write_text('{"entries": "nope"}', encoding="utf-8")
    assert await plugin.reload_state(None) is False

    # Top-level list form with malformed entries/fields; sessions are cleared.
    await group(plugin, "*kai help", uid=1, gid=gid)
    assert gid in plugin.sessions
    take(bot)
    entries = [
        "garbage",
        42,
        None,
        {
            "scope": 123,
            "cn_name": "只有中文",
            "pinyin_key": "zyzw",
            "aliases": ["别名", 5, None, "  ", "别名"],
        },
        {"cn_name": "", "en_name": ""},
        {
            "scope": "Pack",
            "cn_name": "地图甲",
            "en_name": "Map A",
            "pinyin_key": "d tj",
            "english_key": "Map A",
            "aliases": "notalist",
        },
        {
            "scope": "Pack",
            "cn_name": "无拼音",
            "en_name": "No Pinyin",
            "pinyin_key": "",
            "english_key": "nopin",
        },
    ]
    (directory / "letterbank.json").write_text(
        json.dumps(entries, ensure_ascii=False), encoding="utf-8"
    )
    assert await plugin.reload_state(None) is True
    assert plugin.sessions == {}
    assert [entry.cn_name for entry in plugin.bank] == ["只有中文", "地图甲", "无拼音"]
    first, second, third = plugin.bank
    assert first.scope == "" and first.pinyin_key == "zyzw"
    assert first.aliases == ("别名", "别名")
    assert second.scope == "Pack" and second.pinyin_key == "dtj"
    assert second.english_key == "mapa" and second.aliases == ()
    assert third.pinyin_key == "" and third.english_key == "nopin"

    await group(plugin, "*kai scopes", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "可用合集(1): Pack")]
    for text, reply in (
        ("*kai scope Pack", "已切换到合集范围: Pack"),
        ("*kai scope all", "已取消合集限制。"),
        ("*kai range mixed", "题型已设置为: mixed"),
        ("*kai start", None),
    ):
        await group(plugin, text, uid=1, gid=gid)
        sent = take(bot)
        if reply is not None:
            assert sent == [Sent("group", gid, 1, reply)]
    session = plugin.sessions[gid]
    assert [q.answer for q in session.questions] == ["只有中文", "地图甲", "Map A", "No Pinyin"]
    assert [q.key for q in session.questions] == ["zyzw", "dtj", "mapa", "nopin"]
    assert session.questions[0].accepted_answers == ["只有中文", "别名"]

    # Reloading a broken bank clears the running session and returns False.
    (directory / "letterbank.json").write_text("[", encoding="utf-8")
    assert await plugin.reload_state(None) is False
    assert plugin.sessions == {}
    assert plugin.bank == []


@pytest.mark.asyncio
async def test_guessletter_seeded_rng_controls_question_selection(tmp_path: Path):
    directory = tmp_path / "seeded"
    plugin, bot, _ = make_gl(directory)
    gid = 960
    # ASCII + a couple of group names; the board content is not the focus here.
    bot.group_names.update(name_map(gid, {1: "甲"}))

    seed = 20240607
    plugin.rng = random.Random(seed)
    for text in ("*kai scope all", "*kai range mixed", "*kai count 5"):
        await group(plugin, text, uid=1, gid=gid)
    take(bot)
    await group(plugin, "*kai start", uid=1, gid=gid)
    take(bot)

    expected_answers = [
        "草莓酱",
        "Strawberry Jam",
        "塞莱斯特",
        "Celeste",
        "旧城区",
        "Old Site",
        "示例地图",
        "Example Map",
    ]
    expected_keys = ["cmj", "sjam", "sls", "celeste", "jqc", "oldsite", "sldt", "emap"]
    simulation = random.Random(seed)
    remaining = list(range(len(expected_answers)))
    picked_answers: list[str] = []
    picked_keys: list[str] = []
    for _ in range(5):
        position = simulation.randrange(len(remaining))
        index = remaining.pop(position)
        picked_answers.append(expected_answers[index])
        picked_keys.append(expected_keys[index])

    session = plugin.sessions[gid]
    assert [q.answer for q in session.questions] == picked_answers
    assert [q.key for q in session.questions] == picked_keys
    assert len(picked_answers) == 5


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Strawberry-Jam! ", "strawberryjam"),
        ("蔚蓝，开字母！", "蔚蓝开字母"),
        ("ABC_def 123", "abcdef123"),
        ("Ｃeleste", "eleste"),  # full-width C is dropped, ASCII letters kept
        ("𠀀Ab", "ab"),  # outside the CJK BMP range is dropped, ASCII kept
        ("---", ""),
        ("", ""),
    ],
)
def test_guessletter_normalization_helpers(raw: str, expected: str):
    assert _norm_answer(raw) == expected


def test_guessletter_key_and_mask_helpers_keep_unicode_intact():
    assert _norm_key("  StrawBERRY JAM\t") == "strawberryjam"
    assert _norm_key("合集 A") == "合集a"
    # Character-based spacing: multi-byte characters stay valid UTF-8.
    assert _spaced_mask("地图a") == "地 图 a"
    assert _spaced_mask("ab") == "a b"
    assert _spaced_mask("") == ""


@pytest.mark.asyncio
async def test_guessletter_malformed_and_extreme_inputs_do_not_crash(tmp_path: Path):
    plugin, bot, _ = make_gl(tmp_path)
    gid = 970
    bot.group_names.update(name_map(gid, {1: "甲", 2: "乙"}))
    for text, uid in (
        ("*kai create", 1),
        ("*kai join", 1),
        ("*kai join", 2),
        ("*kai scope Celeste", 1),
        ("*kai range mixed", 1),
        ("*kai count 2", 1),
        ("*kai start", 1),
    ):
        await group(plugin, text, uid=uid, gid=gid)
    take(bot)
    take_api(bot)

    # A row number beyond Python's int-string limit must behave like a bad row
    # (``operator>>`` overflow), not raise out of the message handler.
    await group(plugin, "*kai guess " + "9" * 5000 + " x", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 1, "用法: *kai guess <row> <answer>")]

    # Long wrong answers and a non-ASCII opening letter are handled normally.
    await group(plugin, "*kai guess 1 " + "a" * 5000, uid=2, gid=gid, mid=40)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 40, "emoji_id": "424"})]
    assert take(bot)[-1].text.startswith("题板(2)")
    await group(plugin, "*kai open 你", uid=1, gid=gid)
    sent = take(bot)
    assert sent[0].text.startswith("该字母不存在或已全部打开\n题板(2)")

    # Normalized answer consisting only of combining marks is simply wrong.
    await group(plugin, "*kai guess 1 \u0301\u0301", uid=2, gid=gid, mid=41)
    assert take_api(bot) == [("set_msg_emoji_like", {"message_id": 41, "emoji_id": "424"})]
    assert take(bot)[-1].text.startswith("题板(2)")
    assert plugin.sessions[gid].started


@pytest.mark.asyncio
async def test_nggame_malformed_quit_at_segment_does_not_crash(tmp_path: Path):
    plugin, bot, _ = make_ng(tmp_path)
    gid = 250
    bot.group_names.update({(gid, 1): "甲", (gid, 2): "乙"})
    await ng_start_two_player_init(plugin, bot, gid)

    # Truncated [CQ:at] has no "]" and no qq -> victim falls back to the sender.
    await group(plugin, "*ng quit [CQ:at,", uid=1, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "甲 已退出游戏。")]
    game = plugin._games[gid]
    assert game.get_players() == [2] and game.get_vic(2) == 2
    assert plugin._init_group_by_user == {2: gid}

    # A qq field without digits behaves like "no @": sender quits.
    await group(plugin, "*ng quit [CQ:at,qq=abc]", uid=2, gid=gid)
    assert take(bot) == [Sent("group", gid, 0, "乙 已退出游戏。")]
    assert game.get_players() == [] and game.get_state() == GameState.INIT


# ---------------------------------------------------------------------------
# Real runtime + FakeOneBot integration
# ---------------------------------------------------------------------------


def runtime_config(fake_onebot: Any) -> AppConfig:
    config = AppConfig()
    config.onebot.api_base = fake_onebot.api_base
    config.onebot.listen_host = "127.0.0.1"
    config.onebot.listen_port = 0
    config.onebot.access_token = "test-token"
    config.onebot.request_timeout = 5.0
    config.admin.operators = [10001]
    config.recovery.enabled = True
    config.recovery.check_interval_seconds = 3600
    return config


def group_event(text: str, uid: int, gid: int, mid: int) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": gid,
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


def private_event(text: str, uid: int, mid: int) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "user_id": uid,
        "message_id": mid,
        "message": text,
        "raw_message": text,
    }


def grouped_messages(fake_onebot: Any, gid: int) -> list[str]:
    return [
        str(payload.get("message", ""))
        for payload in fake_onebot.sent_messages()
        if payload.get("message_type") == "group" and payload.get("group_id") == gid
    ]


def private_messages(fake_onebot: Any, uid: int) -> list[str]:
    return [
        str(payload.get("message", ""))
        for payload in fake_onebot.sent_messages()
        if payload.get("message_type") == "private" and payload.get("user_id") == uid
    ]


@pytest.mark.asyncio
async def test_runtime_loads_both_plugins_and_plays_core_flows(fake_onebot, tmp_path: Path):
    runtime = BotRuntime(RuntimePaths.at(tmp_path), runtime_config(fake_onebot))
    await runtime.start()
    try:
        for name in ("guessletter", "NGgame"):
            if name not in runtime.manager.active:
                result = await runtime.manager.enable(name)
                assert result.ok, result.message
        gl = runtime.manager.active["guessletter"].plugin
        ng = runtime.manager.active["NGgame"].plugin
        gl.rng = FixedRng()
        ng.rng = FixedRng()

        # --- guessletter through the real runtime HTTP pipeline
        write_bank(runtime.paths.plugin_config_dir / "guessletter")
        result = await runtime.manager.reload_state("guessletter")
        assert result.ok
        assert len(gl.bank) == 4
        fake_onebot.nicknames.update({20001: "甲", 20002: "乙"})
        fake_onebot.clear()

        gid = 30001
        await runtime.submit_event(group_event("*kai go", 20001, gid, 501))
        msgs = grouped_messages(fake_onebot, gid)
        assert any("自由模式开始" in msg for msg in msgs)
        assert any(msg.startswith("题板(1)") and "_ _ _" in msg for msg in msgs)

        # Wrong guess uses the emoji API and its fallback reply on the fake server.
        fake_onebot.fail_actions.add("set_msg_emoji_like")
        await runtime.submit_event(group_event("*kai guess 1 不对", 20002, gid, 502))
        assert fake_onebot.find("set_msg_emoji_like", emoji_id="424")
        msgs = grouped_messages(fake_onebot, gid)
        assert "[CQ:reply,id=502]回答错误。" in msgs
        assert any(
            msg.startswith("题板(1)")
            for msg in msgs[msgs.index("[CQ:reply,id=502]回答错误。") + 1 :]
        )
        fake_onebot.fail_actions.discard("set_msg_emoji_like")

        # Wrong row then correct normalized guess; alias "草莓" solves the question.
        await runtime.submit_event(group_event("*kai guess 1 草莓", 20002, gid, 503))
        msgs = grouped_messages(fake_onebot, gid)
        assert "回答正确！第 1 题答案：草莓酱" in msgs
        assert "全部题目已猜完，游戏结束。" in msgs

        # --- NGgame through the real runtime HTTP pipeline
        fake_onebot.clear()
        ng_gid = 30002
        await runtime.submit_event(group_event("*ng create", 20001, ng_gid, 601))
        await runtime.submit_event(group_event("*ng join", 20001, ng_gid, 602))
        await runtime.submit_event(group_event("*ng join", 20002, ng_gid, 603))
        await runtime.submit_event(group_event("*ng start", 20001, ng_gid, 604))
        msgs = grouped_messages(fake_onebot, ng_gid)
        assert "房间已创建。使用 *ng join 加入，人齐后 *ng start 开始选词。" in msgs
        assert "目标已分配，请私聊机器人设置 NG 词。" in msgs
        # FixedRng keeps the sorted ring 20001 -> 20002 -> 20001.
        assert "请为 乙 设置 NG 词" in private_messages(fake_onebot, 20001)
        assert "请为 甲 设置 NG 词" in private_messages(fake_onebot, 20002)

        await runtime.submit_event(private_event("苹果", 20001, 605))
        await runtime.submit_event(private_event("香蕉", 20002, 606))
        msgs = grouped_messages(fake_onebot, ng_gid)
        assert "甲 已设置 NG 词！（1/2）" in msgs
        assert "乙 已设置 NG 词！（2/2）" in msgs

        await runtime.submit_event(group_event("*ng go", 20001, ng_gid, 607))
        assert "乙 -> 苹果" in private_messages(fake_onebot, 20001)
        assert "甲 -> 香蕉" in private_messages(fake_onebot, 20002)

        await runtime.submit_event(group_event("好想吃苹果", 20002, ng_gid, 608))
        assert fake_onebot.find("set_msg_emoji_like", emoji_id="128165")
        msgs = grouped_messages(fake_onebot, ng_gid)
        assert "乙  Out！NG 词是 苹果" in msgs
        assert "游戏结束！获胜者是 甲！" in msgs
        # The runtime loads built-ins under a generated module name, so compare
        # enum values rather than enum class identity.
        assert ng._games[ng_gid].get_state().value == "idle"
    finally:
        await runtime.stop()
