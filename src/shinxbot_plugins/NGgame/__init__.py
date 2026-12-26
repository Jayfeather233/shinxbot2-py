"""Default ``NGgame`` function plugin: an in-group NG word game.

Python port of ``plugins/shinxbot2-plugins/functions/NGgame``.  Each group owns
one state machine::

    idle --create--> join --start--> init --go--> work
      ^                |               |           |
      +--------- abort / quit / all players lose --+

Group commands use ``*ng`` / ``*ng.``.  After ``*ng start`` every player
receives their target privately and sets that target's NG word by private
message.  During ``work`` any group message (including ``[CQ:at]`` segments
after expanding them to display names) that contains a player's NG word knocks
that player out.  ``*ng guess <word>`` lets a player self-check.

All state lives in memory on the plugin instance (one instance per process).
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from enum import Enum
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import extract_qq_from_at_segment, trim

__all__ = [
    "PLUGIN",
    "GameState",
    "NGGame",
    "NGgamePlugin",
    "Player",
]

_HELP_SUMMARY = "NG 游戏：不要说挑战。帮助：*ng.help"
_DETAIL_HELP = "\n".join(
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
_NO_ROOM = "当前没有房间，请先使用 *ng create。"
_NO_GAME = "当前没有进行中的游戏。"


class GameState(Enum):
    IDLE = "idle"
    JOIN = "join"
    INIT = "init"
    WORK = "work"


@dataclass
class Player:
    id: int
    pre_id: int = 0
    nex_id: int = 0
    word: str = ""
    alive: bool = True


class NGGame:
    """Pure in-memory state holder ported from the C++ ``NGGame`` class."""

    def __init__(self) -> None:
        self.state: GameState = GameState.IDLE
        self.ng: dict[int, Player] = {}

    # --------------------------------------------------------- player actions
    def join(self, user_id: int) -> bool:
        if user_id in self.ng:
            return False
        self.ng[user_id] = Player(user_id)
        return True

    def set(self, user_id: int, word: str) -> bool:
        player = self.ng.get(user_id)
        if player is None:
            return False
        player.word = word
        return True

    def lose(self, user_id: int) -> bool:
        player = self.ng.get(user_id)
        if player is None or not player.alive:
            return False
        player.alive = False
        return True

    def quit(self, user_id: int) -> bool:
        player = self.ng.get(user_id)
        if player is None:
            return False

        pre_id = player.pre_id
        nex_id = player.nex_id
        # Splice the quitting player out of the ring.  The successor inherits
        # the NG word that targeted the quitting player, exactly like C++.
        if pre_id != 0 and nex_id != 0 and pre_id != user_id and nex_id != user_id:
            pre = self.ng.get(pre_id)
            nex = self.ng.get(nex_id)
            if pre is not None and nex is not None:
                pre.nex_id = nex_id
                nex.pre_id = pre_id
                nex.word = player.word

        del self.ng[user_id]
        return True

    # ----------------------------------------------------------- game actions
    def set_state(self, next_state: GameState) -> None:
        self.state = next_state

    def get_state(self) -> GameState:
        return self.state

    def link(self, rng: Any = None) -> None:
        """Shuffle the players into a ring: every player targets ``nex_id``."""

        shuffler = random if rng is None else rng
        # C++ iterates ``std::map`` (ascending uid) before shuffling.
        player_list = sorted(self.ng)
        shuffler.shuffle(player_list)
        for index, current in enumerate(player_list):
            nxt = player_list[(index + 1) % len(player_list)]
            self.ng[current].nex_id = nxt
            self.ng[nxt].pre_id = current

    def abort(self) -> None:
        self.state = GameState.IDLE
        self.ng.clear()

    # ---------------------------------------------------------------- queries
    def get_ng(self, user_id: int) -> str:
        player = self.ng.get(user_id)
        return "" if player is None else player.word

    def get_vic(self, user_id: int) -> int:
        player = self.ng.get(user_id)
        if player is None:
            return 0
        if player.nex_id == 0 or player.nex_id not in self.ng:
            return 0
        return player.nex_id

    def get_winner(self) -> int:
        if self.state != GameState.WORK:
            return 0
        for user_id in sorted(self.ng):
            if self.ng[user_id].alive:
                return user_id
        return 0

    def get_players(self) -> list[int]:
        return sorted(self.ng)

    def get_lazy(self) -> list[int]:
        lazy: list[int] = []
        for user_id in sorted(self.ng):
            player = self.ng[user_id]
            if not player.word and player.pre_id != 0:
                lazy.append(player.pre_id)
        return lazy

    def ready_cnt(self) -> int:
        return sum(1 for player in self.ng.values() if player.word)

    def is_alive(self, user_id: int) -> bool:
        player = self.ng.get(user_id)
        return player is not None and player.alive

    def check_ng(self, content: str, user_id: int) -> bool:
        player = self.ng.get(user_id)
        if self.state != GameState.WORK or player is None or not player.alive or not player.word:
            return False
        return player.word in content

    def check_end(self) -> bool:
        return self.state == GameState.WORK and self.alive_cnt() <= 1

    def alive_cnt(self) -> int:
        return sum(1 for player in self.ng.values() if player.alive)

    def total_cnt(self) -> int:
        return len(self.ng)

    def dead_cnt(self) -> int:
        return self.total_cnt() - self.alive_cnt()


class NGgamePlugin(Plugin):
    name = "NGgame"
    version = "1.0.0"
    description = "NG 游戏：为群友设置 NG 词并互相诱导触发"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        # C++ keeps these as process-wide maps; the Python port scopes them to
        # the plugin instance so hot reloads start with a clean slate.
        self._games: dict[int, NGGame] = {}
        self._init_group_by_user: dict[int, int] = {}
        # Injectable RNG (tests can assign ``random.Random(seed)`` or a stub).
        self.rng: Any = random.Random()

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return _HELP_SUMMARY

    # ------------------------------------------------------------- lifecycle
    # NGgame has no persisted state; like C++, ``reload_state`` keeps the
    # default ``False`` ("nothing to reload") and leaves running games alone.

    # --------------------------------------------------------------- helpers
    def _clear_init_index_for_group(self, group_id: int) -> None:
        for user_id in [uid for uid, gid in self._init_group_by_user.items() if gid == group_id]:
            self._init_group_by_user.pop(user_id, None)

    def _rebuild_init_index_for_group(self, group_id: int, game: NGGame) -> None:
        self._clear_init_index_for_group(group_id)
        if game.get_state() != GameState.INIT:
            return
        for user_id in game.get_players():
            self._init_group_by_user[user_id] = group_id

    async def _display_name(self, meta: MsgMeta, user_id: int) -> str:
        try:
            return await self.ctx.bot.display_name_in_group(meta, user_id)
        except Exception:
            # The C++ helper falls back to "用户<uid>" when the lookup fails.
            return f"用户{int(user_id)}"

    async def _username(self, group_id: int, user_id: int) -> str:
        try:
            return await self.ctx.bot.get_username(user_id, group_id)
        except Exception:
            return ""

    async def _send_group(self, group_id: int, content: str) -> None:
        await self.ctx.bot.send(content, MsgMeta("group", 0, group_id, 0))

    async def _send_private(self, user_id: int, content: str) -> None:
        await self.ctx.bot.send(content, MsgMeta("private", user_id, 0, 0))

    async def _react_or_reply(self, meta: MsgMeta, emoji_id: str, fallback_text: str) -> None:
        ok = False
        try:
            response = await self.ctx.bot.call(
                "set_msg_emoji_like", {"message_id": meta.message_id, "emoji_id": emoji_id}
            )
            ok = isinstance(response, dict) and response.get("status") == "ok"
        except Exception:
            ok = False
        if not ok and fallback_text:
            await self.ctx.bot.send(f"[CQ:reply,id={meta.message_id}]{fallback_text}", meta)

    @staticmethod
    def _extract_first_at(cq: str) -> int:
        at_pos = cq.find("[CQ:at,")
        if at_pos < 0:
            return 0
        at_end = cq.find("]", at_pos)
        if at_end < 0:
            return 0
        return extract_qq_from_at_segment(cq[at_pos : at_end + 1])

    async def _expand_at(self, raw: str, meta: MsgMeta) -> str:
        result = raw
        search_pos = 0
        while True:
            at_pos = result.find("[CQ:at,", search_pos)
            if at_pos < 0:
                break
            at_end = result.find("]", at_pos)
            if at_end < 0:
                break
            segment = result[at_pos : at_end + 1]
            qq = extract_qq_from_at_segment(segment)
            if qq:
                replacement = "@" + await self._username(int(meta.group_id), qq)
                result = result[:at_pos] + replacement + result[at_end + 1 :]
                search_pos = at_pos + len(replacement)
            else:
                search_pos = at_end + 1
        return result

    async def _render_overall(self, game: NGGame, meta: MsgMeta) -> str:
        lines: list[str] = []
        for user_id in game.get_players():
            name = await self._username(int(meta.group_id), user_id)
            player = game.ng[user_id]
            if player.alive:
                lines.append(f"{name}: alive")
            else:
                lines.append(f"{name} -> {player.word}")
        return "\n".join(lines)

    async def _render_info(self, game: NGGame, user_id: int, meta: MsgMeta) -> str:
        lines: list[str] = []
        for other_id in game.get_players():
            if other_id == user_id:
                continue
            name = await self._username(int(meta.group_id), other_id)
            lines.append(f"{name} -> {game.get_ng(other_id)}")
        return "\n".join(lines)

    async def _finish_game(self, group_id: int, game: NGGame, meta: MsgMeta) -> None:
        winner = game.get_winner()
        await self._send_group(
            group_id, "游戏结束！获胜者是 " + await self._display_name(meta, winner) + "！"
        )
        self._clear_init_index_for_group(group_id)
        game.abort()

    # ------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        if meta.message_type == "group":
            await self._handle_group(message.text, meta)
        elif meta.message_type == "private":
            await self._handle_private(message.text, meta)

    async def _handle_private(self, message: str, meta: MsgMeta) -> None:
        uid = int(meta.user_id)
        group_id = self._init_group_by_user.get(uid)
        if group_id is None:
            return

        game = self._games.get(group_id)
        if game is None or game.get_state() != GameState.INIT:
            self._init_group_by_user.pop(uid, None)
            return
        victim = game.get_vic(uid)
        if not victim:
            self._init_group_by_user.pop(uid, None)
            return

        # The whole private message (untrimmed) is the NG word, like C++.
        game.set(victim, message)
        ready = game.ready_cnt()
        total = game.total_cnt()

        # C++ builds both names from the *private* message metadata, so it uses
        # the stranger nickname (not the group card) here.
        victim_name = await self._display_name(meta, victim)
        setter_name = await self._display_name(meta, uid)

        await self._send_private(uid, f"已为 {victim_name} 设置 NG 词：{message}")
        await self._send_group(group_id, f"{setter_name} 已设置 NG 词！（{ready}/{total}）")

    async def _handle_group(self, message: str, meta: MsgMeta) -> None:
        uid = int(meta.user_id)
        group_id = int(meta.group_id)
        game = self._games.get(group_id)

        normalized = trim(message)
        cmd = ""
        is_ng_command = False
        if normalized == "*ng":
            is_ng_command = True
        elif normalized.startswith("*ng "):
            is_ng_command = True
            cmd = trim(normalized[4:])
        elif normalized.startswith("*ng."):
            is_ng_command = True
            cmd = trim(normalized[4:])

        # Self-check: any command body starting with "guess" takes this branch.
        if is_ng_command and cmd.startswith("guess"):
            if game is None:
                await self._send_group(group_id, _NO_ROOM)
                return
            guess = trim(cmd[5:]) if len(cmd) > 5 else ""
            if game.check_ng(guess, uid):
                await self._react_or_reply(meta, "9989", "自检成功")
                await self._send_group(group_id, "恭喜！你的 NG 词是 " + guess)
                await self._finish_game(group_id, game, meta)
            else:
                await self._react_or_reply(meta, "12951", "自检失败")
                await self._send_group(
                    group_id, "很遗憾，你的 NG 词是 " + game.get_ng(uid) + "\n下次加油！"
                )
                game.lose(uid)
                if game.check_end():
                    await self._finish_game(group_id, game, meta)
            return

        # During the work phase every group message can trip a player's NG word.
        if game is not None and game.get_state() == GameState.WORK:
            expanded = await self._expand_at(message, meta)
            if game.check_ng(expanded, uid):
                await self._react_or_reply(meta, "128165", "触发 NG 词")
                await self._send_group(
                    group_id,
                    await self._display_name(meta, uid) + "  Out！NG 词是 " + game.get_ng(uid),
                )
                game.lose(uid)
                if game.check_end():
                    await self._finish_game(group_id, game, meta)

        if not is_ng_command:
            return

        if cmd == "create":
            await self._cmd_create(group_id, game, meta)
        elif cmd == "start":
            await self._cmd_start(group_id, game, meta)
        elif cmd == "go":
            await self._cmd_go(group_id, game, meta)
        elif cmd == "join":
            await self._cmd_join(group_id, game, meta)
        elif cmd == "abort":
            await self._cmd_abort(group_id, game, meta)
        elif cmd == "state":
            await self._cmd_state(group_id, game, meta)
        elif cmd in ("help", ".help"):
            await self._send_group(group_id, _DETAIL_HELP)
        elif cmd.startswith("quit"):
            await self._cmd_quit(group_id, game, message, meta)
        else:
            await self._send_group(group_id, "未知命令，请使用 *ng.help 查看帮助。")

    # --------------------------------------------------------------- commands
    async def _cmd_create(self, group_id: int, game: NGGame | None, meta: MsgMeta) -> None:
        if game is None:
            game = NGGame()
            self._games[group_id] = game
        if game.get_state() != GameState.IDLE:
            await self._send_group(group_id, "已有游戏正在进行，可用 *ng state 查看状态。")
            return
        self._clear_init_index_for_group(group_id)
        game.set_state(GameState.JOIN)
        await self._send_group(
            group_id, "房间已创建。使用 *ng join 加入，人齐后 *ng start 开始选词。"
        )

    async def _cmd_start(self, group_id: int, game: NGGame | None, meta: MsgMeta) -> None:
        if game is None:
            await self._send_group(group_id, _NO_ROOM)
            return
        if game.get_state() != GameState.JOIN:
            await self._send_group(group_id, "*ng start 只能在创建并加入阶段使用。")
            return
        if game.total_cnt() <= 1:
            await self._send_group(group_id, "拉上朋友一起玩吧！")
            return
        game.set_state(GameState.INIT)
        game.link(self.rng)
        self._rebuild_init_index_for_group(group_id, game)
        await self._send_group(group_id, "目标已分配，请私聊机器人设置 NG 词。")
        # send_vic: tell each player whom they must set a word for.
        for player_id in game.get_players():
            victim = game.get_vic(player_id)
            if not victim:
                continue
            await self._send_private(
                player_id, "请为 " + await self._display_name(meta, victim) + " 设置 NG 词"
            )

    async def _cmd_go(self, group_id: int, game: NGGame | None, meta: MsgMeta) -> None:
        if game is None:
            await self._send_group(group_id, _NO_ROOM)
            return
        if game.get_state() != GameState.INIT:
            await self._send_group(group_id, "*ng go 只能在设置好 NG 词后使用。")
            return
        if game.ready_cnt() != game.total_cnt():
            lazy_list = game.get_lazy()
            content = ""
            for player_id in lazy_list:
                content += await self._display_name(meta, player_id) + "、"
            if content:
                # C++ used pop_back() here, chopping one byte off the 3-byte
                # UTF-8 "、" and corrupting the message.  Remove the whole
                # character (the Python string is already character based).
                content = content[:-1] + " 还没有设置 NG 词"
            else:
                content = "仍有玩家未设置 NG 词。"
            await self._send_group(group_id, content)
            return

        self._clear_init_index_for_group(group_id)
        game.set_state(GameState.WORK)
        await self._send_group(group_id, "游戏开始！请查看私聊~")
        # send_list: privately show everyone the words set for the others.
        for player_id in game.get_players():
            await self._send_private(player_id, await self._render_info(game, player_id, meta))

    async def _cmd_join(self, group_id: int, game: NGGame | None, meta: MsgMeta) -> None:
        uid = int(meta.user_id)
        if game is None or game.get_state() == GameState.IDLE:
            await self._send_group(group_id, _NO_ROOM)
            return
        if game.get_state() != GameState.JOIN:
            await self._send_group(group_id, "当前阶段无法加入，请等待本局结束。")
            return
        if not game.join(uid):
            await self._send_group(group_id, "你已经在本局游戏中了。")
            return
        await self._send_group(
            group_id,
            await self._display_name(meta, uid)
            + f" 已加入，当前房间：{game.total_cnt()}人 \n请添加Bot好友以便私聊设置 NG 词",
        )

    async def _cmd_quit(
        self, group_id: int, game: NGGame | None, message: str, meta: MsgMeta
    ) -> None:
        uid = int(meta.user_id)
        if game is None:
            await self._send_group(group_id, _NO_ROOM)
            return
        quit_pos = message.find("quit")
        victim = self._extract_first_at(message[quit_pos:] if quit_pos >= 0 else message)
        victim = victim or uid
        if not game.quit(victim):
            await self._send_group(group_id, "目标不在当前游戏中。")
            return
        await self._send_group(group_id, await self._display_name(meta, victim) + " 已退出游戏。")
        if game.get_state() == GameState.INIT:
            self._rebuild_init_index_for_group(group_id, game)
        if game.check_end():
            await self._finish_game(group_id, game, meta)

    async def _cmd_abort(self, group_id: int, game: NGGame | None, meta: MsgMeta) -> None:
        if game is None:
            await self._send_group(group_id, _NO_GAME)
            return
        self._clear_init_index_for_group(group_id)
        game.abort()
        await self._send_group(group_id, "游戏已终止。")

    async def _cmd_state(self, group_id: int, game: NGGame | None, meta: MsgMeta) -> None:
        uid = int(meta.user_id)
        if game is None:
            await self._send_group(group_id, _NO_GAME)
            return
        state = game.get_state()
        if state == GameState.IDLE:
            await self._send_group(group_id, _NO_GAME)
        elif state == GameState.JOIN:
            await self._send_group(group_id, f"加入阶段：{game.total_cnt()} 人。")
        elif state == GameState.INIT:
            await self._send_group(
                group_id,
                f"设置 NG 词阶段（{game.ready_cnt()}/{game.total_cnt()}）",
            )
            await self._send_private(
                uid, "你的目标是 " + await self._display_name(meta, game.get_vic(uid))
            )
        elif state == GameState.WORK:
            await self._send_group(group_id, await self._render_overall(game, meta))
            await self._send_private(uid, await self._render_info(game, uid, meta))


PLUGIN = NGgamePlugin
