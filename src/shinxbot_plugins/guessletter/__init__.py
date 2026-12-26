"""Default ``guessletter`` function plugin: 蔚蓝开字母.

Python port of ``plugins/shinxbot2-plugins/functions/guessletter``.  A session
is kept per group in memory.  The word bank is read from
``ctx.config_dir/letterbank.json`` (the migrated legacy location); a missing or
invalid bank simply leaves the plugin with no questions.

Commands are prefixed with ``*kai`` (also ``*ba`` and ``*开字母``)::

    *kai.help / *kai / *kai 帮助
    *kai create / *kai 组局       *kai join / *kai 加入
    *kai quit / *kai 退出         *kai go
    *kai count N / *kai 数量 N    *kai range pinyin|english|mixed / *kai 范围 ...
    *kai scope <name> / *kai scopes
    *kai start / *kai 开始        *kai status / *kai 状态
    *kai open <letter> / *kai 开 <letter>
    *kai guess <row> <answer> / *kai 猜 <row> <answer>
    *kai score|rank / *kai 积分榜
    *kai reveal <row> / *kai 揭露 <row>   (host or admin)
    *kai abort / *kai 终止                (host or admin)

Free mode (``*kai go``) lets any group member open a letter or guess, with a
per-user 30 second opening cooldown tracked by message timestamps (no
background timer).  Normal mode rotates turns among joined players.
"""

from __future__ import annotations

import inspect
import json
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import my_string_to_int64, trim

__all__ = [
    "PLUGIN",
    "BankEntry",
    "GuessLetterPlugin",
    "Question",
    "Session",
]

_HELP_SUMMARY = "蔚蓝开字母：轮流开字母并抢答地图名。帮助：*kai.help"
_DETAIL_HELP = "\n".join(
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
_COMMAND_PREFIXES = ("*kai", "*ba", "*开字母")
_EMPTY_BANK_ERROR = "题库为空，请编辑: config/features/guessletter/letterbank.json"
_COOLDOWN_SECONDS = 30.0

_ASCII_SPACES = " \t\n\v\f\r"
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_INT_PREFIX_RE = re.compile(r"[ \t\n\v\f\r]*([+-]?[0-9]+)")


def _monotonic() -> float:
    """Clock used for the free-mode cooldown (monkeypatchable in tests)."""

    return time.monotonic()


def _to_lower_ascii(value: str) -> str:
    return value.translate(_ASCII_LOWER)


def _is_ascii_space(char: str) -> bool:
    return char in _ASCII_SPACES


def _is_ascii_alpha_num(char: str) -> bool:
    return ("0" <= char <= "9") or ("a" <= char <= "z") or ("A" <= char <= "Z")


def _norm_key(value: str) -> str:
    """C++ ``norm_key``: drop ASCII whitespace and lowercase ASCII."""

    out: list[str] = []
    for char in value:
        if _is_ascii_space(char):
            continue
        if "A" <= char <= "Z":
            char = chr(ord(char) + 32)
        out.append(char)
    return "".join(out)


def _norm_answer(value: str) -> str:
    """Case-fold and keep only ``0-9``, ``a-z`` and CJK ``U+4E00..U+9FFF``."""

    out: list[str] = []
    for char in value:
        lowered = char.lower()
        if len(lowered) != 1:
            # ``towlower`` in C++ yields one wchar; ignore expanding mappings.
            continue
        if ("0" <= lowered <= "9") or ("a" <= lowered <= "z") or ("\u4e00" <= lowered <= "\u9fff"):
            out.append(lowered)
    return "".join(out)


def _spaced_mask(value: str) -> str:
    """``spaced_mask``: one space between characters.

    The C++ version walks bytes and would tear multi-byte UTF-8 characters
    apart; iterating characters keeps ASCII output identical and is safe for
    non-ASCII keys.
    """

    return " ".join(value)


def _make_shown(key: str) -> list[str]:
    return ["_" if _is_ascii_alpha_num(char) else char for char in key]


def _append_unique_answer(destination: list[str], candidate: str) -> None:
    text = trim(candidate)
    if not text:
        return
    normalized = _norm_answer(text)
    if not normalized:
        return
    for existing in destination:
        if _norm_answer(existing) == normalized:
            return
    destination.append(text)


def _as_string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _parse_row_and_answer(body: str) -> tuple[int, str]:
    """Mimic ``std::istringstream >> row; std::getline(iss, answer)``."""

    match = _INT_PREFIX_RE.match(body)
    if match is None:
        return 0, ""
    try:
        row = int(match.group(1))
    except (ValueError, OverflowError):
        # Huge digit runs (beyond Python's int string limit) fail parsing just
        # like an out-of-range ``operator>>``: behave as an invalid row.
        return 0, ""
    rest = body[match.end() :]
    newline = rest.find("\n")
    if newline >= 0:
        rest = rest[:newline]
    return row, trim(rest)


@dataclass(frozen=True)
class BankEntry:
    scope: str
    cn_name: str
    en_name: str
    pinyin_key: str
    english_key: str
    aliases: tuple[str, ...] = ()


@dataclass
class Question:
    answer: str
    cn_answer: str
    key: str
    shown: list[str]
    accepted_answers: list[str]
    solved: bool = False
    solved_by: int = 0


@dataclass
class Session:
    started: bool = False
    free_mode: bool = False
    host: int = 0
    players: list[int] = field(default_factory=list)
    round_idx: int = 0
    question_count: int = 5
    range: str = "pinyin"
    scope: str = "StrawberryJam"
    questions: list[Question] = field(default_factory=list)
    scores: dict[int, int] = field(default_factory=dict)
    opened_letters: set[str] = field(default_factory=set)
    last_open_at: dict[int, float] = field(default_factory=dict)


class GuessLetterPlugin(Plugin):
    name = "guessletter"
    version = "1.0.0"
    description = "蔚蓝开字母：轮流开字母并抢答地图名"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self.bank: list[BankEntry] = []
        self.sessions: dict[int, Session] = {}
        # Injectable RNG (tests can assign ``random.Random(seed)`` or a stub).
        self.rng: Any = random.Random()
        self._load_bank()

    # -------------------------------------------------------------- lifecycle
    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return _HELP_SUMMARY

    async def reload_state(self, meta: MsgMeta | None = None) -> bool:
        """Clear every group session and reload the letter bank."""

        self.sessions.clear()
        return self._load_bank()

    def _log_warning(self, message: str) -> None:
        logger = getattr(self.ctx, "logger", None)
        if logger is not None:
            try:
                logger.warning(message)
            except Exception:
                pass

    def _bank_path(self) -> Path:
        return Path(self.ctx.config_dir) / "letterbank.json"

    def _load_bank(self) -> bool:
        self.bank = []
        path = self._bank_path()
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return False
        except (OSError, UnicodeDecodeError) as exc:
            self._log_warning(f"failed to read letterbank.json: {exc}")
            return False
        try:
            root = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            self._log_warning(f"invalid letterbank.json: {exc}")
            return False

        if isinstance(root, list):
            entries = root
        elif isinstance(root, dict) and isinstance(root.get("entries"), list):
            entries = root["entries"]
        else:
            return False

        for item in entries:
            if not isinstance(item, dict):
                continue
            scope = trim(_as_string(item.get("scope")))
            cn_name = trim(_as_string(item.get("cn_name")))
            en_name = trim(_as_string(item.get("en_name")))
            pinyin_key = _norm_key(_as_string(item.get("pinyin_key")))
            english_key = _norm_key(_as_string(item.get("english_key")))
            aliases: list[str] = []
            raw_aliases = item.get("aliases")
            if isinstance(raw_aliases, list):
                for alias in raw_aliases:
                    if not isinstance(alias, str):
                        continue
                    alias_text = trim(alias)
                    if alias_text:
                        aliases.append(alias_text)
            if not cn_name and not en_name:
                continue
            self.bank.append(
                BankEntry(
                    scope=scope,
                    cn_name=cn_name,
                    en_name=en_name,
                    pinyin_key=pinyin_key,
                    english_key=english_key,
                    aliases=tuple(aliases),
                )
            )
        return bool(self.bank)

    # ---------------------------------------------------------------- helpers
    def _get_or_create_session(self, group_id: int, host: int) -> Session:
        session = self.sessions.get(group_id)
        if session is None:
            session = Session(host=host, players=[host])
            self.sessions[group_id] = session
        return session

    @staticmethod
    def _in_session(session: Session, user_id: int) -> bool:
        return user_id in session.players

    @staticmethod
    def _advance_turn(session: Session) -> None:
        if session.players:
            session.round_idx = (session.round_idx + 1) % len(session.players)

    @staticmethod
    def _all_solved(session: Session) -> bool:
        return all(question.solved for question in session.questions)

    async def _is_admin(self, meta: MsgMeta) -> bool:
        user_id = int(meta.user_id)
        try:
            operator = self.ctx.bot.is_op(user_id)
            if inspect.isawaitable(operator):
                operator = await operator
            if operator:
                return True
        except Exception:
            pass
        if meta.message_type == "group":
            try:
                return bool(await self.ctx.bot.is_group_admin(int(meta.group_id), user_id))
            except Exception:
                return False
        return False

    async def _display_name(self, meta: MsgMeta, user_id: int) -> str:
        try:
            return await self.ctx.bot.display_name_in_group(meta, int(user_id))
        except Exception:
            return f"用户{int(user_id)}"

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
    def _render_opened_letters(session: Session) -> str:
        letters = sorted(session.opened_letters)
        if not letters:
            return "当前已开字母: （无）"
        return "当前已开字母: " + ",".join(letters)

    async def _render_question_line(self, index: int, question: Question, meta: MsgMeta) -> str:
        line = f"{index + 1}. {_spaced_mask(''.join(question.shown))}"
        if question.solved:
            solver = (
                await self._display_name(meta, question.solved_by) if question.solved_by else "系统"
            )
            cn = trim(question.cn_answer if question.cn_answer else question.answer)
            line += f"\n[{solver}]: {cn}"
        return line

    async def _render_board(self, session: Session, meta: MsgMeta) -> str:
        lines = [
            f"题板({len(session.questions)})",
            f"题型: {session.range} | 合集: {trim(session.scope) or 'all'}",
        ]
        for index, question in enumerate(session.questions):
            lines.append(await self._render_question_line(index, question, meta))
        if session.players and not session.started:
            names = [await self._display_name(meta, user_id) for user_id in session.players]
            lines.append("玩家: " + ",".join(names))
        if session.started and not session.free_mode and session.players:
            current = session.players[session.round_idx % len(session.players)]
            lines.append(
                f"当前轮到: [CQ:at,qq={current}]（{await self._display_name(meta, current)}）"
            )
            lines.append(self._render_opened_letters(session))
        elif session.started and session.free_mode:
            lines.append("自由模式进行中")
            lines.append(self._render_opened_letters(session))
        return trim("\n".join(lines))

    async def _render_scoreboard(self, session: Session, meta: MsgMeta) -> str:
        rows = sorted(session.scores.items(), key=lambda item: (-item[1], item[0]))
        if not rows:
            return "积分榜：暂无积分"
        lines = ["积分榜："]
        for index, (user_id, score) in enumerate(rows, start=1):
            lines.append(f"{index}. {await self._display_name(meta, user_id)} - {score}")
        return trim("\n".join(lines))

    def _build_questions(self, session: Session) -> list[Question]:
        mode = _norm_key(session.range)
        if mode not in ("pinyin", "english", "mixed"):
            mode = "pinyin"
        allow_pinyin = mode in ("pinyin", "mixed")
        allow_english = mode in ("english", "mixed")

        scope_norm = _norm_key(session.scope)
        use_scope_filter = scope_norm not in ("", "all", "*")

        pool: list[Question] = []
        for entry in self.bank:
            if use_scope_filter and _norm_key(entry.scope) != scope_norm:
                continue

            if allow_pinyin and entry.cn_name and entry.pinyin_key:
                accepted: list[str] = []
                _append_unique_answer(accepted, entry.cn_name)
                _append_unique_answer(accepted, entry.en_name)
                for alias in entry.aliases:
                    _append_unique_answer(accepted, alias)
                pool.append(
                    Question(
                        answer=entry.cn_name,
                        cn_answer=entry.cn_name,
                        key=entry.pinyin_key,
                        shown=_make_shown(entry.pinyin_key),
                        accepted_answers=accepted,
                    )
                )

            if allow_english and entry.en_name and entry.english_key:
                accepted = []
                _append_unique_answer(accepted, entry.en_name)
                _append_unique_answer(accepted, entry.cn_name)
                for alias in entry.aliases:
                    _append_unique_answer(accepted, alias)
                pool.append(
                    Question(
                        answer=entry.en_name,
                        cn_answer=entry.cn_name if entry.cn_name else entry.en_name,
                        key=entry.english_key,
                        shown=_make_shown(entry.english_key),
                        accepted_answers=accepted,
                    )
                )

        if not pool:
            return []

        picked: list[Question] = []
        remaining = list(range(len(pool)))
        count = min(len(pool), max(1, session.question_count))
        for _ in range(count):
            position = self.rng.randrange(len(remaining))
            picked.append(pool[remaining[position]])
            remaining.pop(position)
        return picked

    # --------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        if meta.message_type != "group":
            return

        raw = trim(message.text)
        cmd: str | None = None
        for prefix in _COMMAND_PREFIXES:
            if raw.startswith(prefix):
                cmd = trim(raw[len(prefix) :])
                break
        if cmd is None:
            return

        uid = int(meta.user_id)
        group_id = int(meta.group_id)
        lower_cmd = _to_lower_ascii(cmd)
        session = self._get_or_create_session(group_id, uid)

        if cmd == "" or lower_cmd == "help" or lower_cmd == ".help" or cmd == "帮助":
            await self.ctx.bot.send(_DETAIL_HELP, meta)
            return

        if lower_cmd == "create" or cmd == "组局":
            if session.started:
                await self.ctx.bot.send("已有进行中的对局，请先结束当前对局。", meta)
                return
            self.sessions.pop(group_id, None)
            session = self._get_or_create_session(group_id, uid)
            await self.ctx.bot.send("已创建房间，发送 *kai join 加入。", meta)
            await self.ctx.bot.send(await self._render_board(session, meta), meta)
            return

        if lower_cmd == "go":
            if session.started:
                await self.ctx.bot.send("已有进行中的对局，请先结束当前对局。", meta)
                return
            session.host = uid
            session.started = True
            session.free_mode = True
            session.round_idx = 0
            session.players.clear()
            session.questions = self._build_questions(session)
            if not session.questions:
                session.started = False
                await self.ctx.bot.send(_EMPTY_BANK_ERROR, meta)
                return
            session.scores.clear()
            session.opened_letters.clear()
            session.last_open_at.clear()
            await self.ctx.bot.send("自由模式开始：无需加入，任何成员都可开字母或猜题。", meta)
            await self.ctx.bot.send(await self._render_board(session, meta), meta)
            return

        if lower_cmd == "join" or cmd == "加入":
            if session.started:
                await self.ctx.bot.send("游戏已开始，不能加入。", meta)
                return
            if not self._in_session(session, uid):
                session.players.append(uid)
            await self._react_or_reply(meta, "9989", "加入成功。")
            return

        if lower_cmd == "quit" or cmd == "退出":
            if not self._in_session(session, uid):
                return
            session.players = [player for player in session.players if player != uid]
            if not session.players:
                self.sessions.pop(group_id, None)
                await self.ctx.bot.send("所有玩家已退出，房间已关闭。", meta)
                return
            session.round_idx %= len(session.players)
            await self.ctx.bot.send("已退出当前房间。", meta)
            return

        if lower_cmd.startswith("count ") or cmd.startswith("数量 "):
            if session.started:
                await self.ctx.bot.send("游戏已开始，不能修改题目数量。", meta)
                return
            if lower_cmd.startswith("count "):
                text = trim(cmd[len("count ") :])
            else:
                text = trim(cmd[len("数量 ") :])
            n = max(1, min(30, int(my_string_to_int64(text))))
            session.question_count = n
            await self.ctx.bot.send(f"题目数量已设置为 {n}", meta)
            return

        if lower_cmd.startswith("range ") or cmd.startswith("范围 "):
            if session.started:
                await self.ctx.bot.send("游戏已开始，不能修改范围。", meta)
                return
            if lower_cmd.startswith("range "):
                value = trim(cmd[len("range ") :])
            else:
                value = trim(cmd[len("范围 ") :])
            if not value:
                return
            if value == "拼音":
                value = "pinyin"
            elif value == "英文":
                value = "english"
            elif value == "混合":
                value = "mixed"
            else:
                value = _to_lower_ascii(value)
            if value not in ("pinyin", "english", "mixed"):
                await self.ctx.bot.send("范围仅支持: pinyin|english|mixed", meta)
                return
            session.range = value
            await self.ctx.bot.send("题型已设置为: " + value, meta)
            return

        if lower_cmd.startswith("scope "):
            if session.started:
                await self.ctx.bot.send("游戏已开始，不能修改范围。", meta)
                return
            scope = trim(cmd[len("scope ") :])
            if not scope:
                await self.ctx.bot.send("用法: *kai scope <name>", meta)
                return
            if _to_lower_ascii(scope) == "all" or scope == "*":
                session.scope = "all"
                await self.ctx.bot.send("已取消合集限制。", meta)
                return
            session.scope = scope
            await self.ctx.bot.send("已切换到合集范围: " + scope, meta)
            return

        if lower_cmd == "scopes":
            scopes = sorted({entry.scope for entry in self.bank if trim(entry.scope)})
            if not scopes:
                await self.ctx.bot.send("当前题库没有合集字段。", meta)
                return
            await self.ctx.bot.send(f"可用合集({len(scopes)}): " + ", ".join(scopes), meta)
            return

        if lower_cmd in ("score", "rank") or cmd == "积分榜":
            await self.ctx.bot.send(await self._render_scoreboard(session, meta), meta)
            return

        if lower_cmd == "start" or cmd == "开始":
            if session.started:
                await self.ctx.bot.send("游戏已经开始。", meta)
                return
            if not session.players:
                session.players.append(uid)
            session.questions = self._build_questions(session)
            if not session.questions:
                await self.ctx.bot.send(_EMPTY_BANK_ERROR, meta)
                return
            session.scores.clear()
            session.opened_letters.clear()
            session.last_open_at.clear()
            session.started = True
            session.free_mode = False
            session.round_idx = 0
            await self.ctx.bot.send("游戏开始：轮流开字母，任意玩家可抢答。", meta)
            await self.ctx.bot.send(await self._render_board(session, meta), meta)
            return

        if lower_cmd == "status" or cmd == "状态":
            board = await self._render_board(session, meta)
            if not session.started:
                board = "当前未开始。\n" + board
            await self.ctx.bot.send(board, meta)
            return

        if lower_cmd == "abort" or cmd == "终止":
            if not await self._is_admin(meta) and uid != session.host:
                return
            self.sessions.pop(group_id, None)
            await self.ctx.bot.send("游戏已终止。", meta)
            return

        if lower_cmd.startswith("reveal ") or cmd.startswith("揭露 "):
            if not await self._is_admin(meta) and uid != session.host:
                return
            if not session.started:
                return
            if lower_cmd.startswith("reveal "):
                row_text = trim(cmd[len("reveal ") :])
            else:
                row_text = trim(cmd[len("揭露 ") :])
            row = int(my_string_to_int64(row_text)) - 1
            if row < 0 or row >= len(session.questions):
                await self.ctx.bot.send("题号无效。", meta)
                return
            question = session.questions[row]
            question.solved = True
            question.shown = list(question.key)
            question.solved_by = 0
            await self.ctx.bot.send(f"揭露第 {row + 1} 题：{question.answer}", meta)
            if self._all_solved(session):
                await self.ctx.bot.send(await self._render_scoreboard(session, meta), meta)
                self.sessions.pop(group_id, None)
                await self.ctx.bot.send("所有题目已结束。", meta)
                return
            await self.ctx.bot.send(await self._render_board(session, meta), meta)
            return

        if lower_cmd.startswith("open ") or cmd.startswith("开 "):
            if not session.started:
                return
            if not session.free_mode:
                if not session.players:
                    return
                current = session.players[session.round_idx % len(session.players)]
                if uid != current:
                    await self.ctx.bot.send(f"当前应由 [CQ:at,qq={current}] 开字母。", meta)
                    return
            else:
                now = _monotonic()
                last = session.last_open_at.get(uid)
                if last is not None and now - last < _COOLDOWN_SECONDS:
                    await self._react_or_reply(meta, "424", "开字母太快了，请稍后再试。")
                    return
                session.last_open_at[uid] = now

            if lower_cmd.startswith("open "):
                open_body = trim(cmd[len("open ") :])
            else:
                # Use character slicing: "*开 " is 2 characters (C++ chopped
                # bytes and split the UTF-8 encoding of "开").
                open_body = trim(cmd[len("开 ") :])
            letter = trim(open_body)
            if not letter:
                await self.ctx.bot.send("用法: *kai open <letter>", meta)
                return

            ch = _to_lower_ascii(letter[0])
            opened = False
            for question in session.questions:
                if question.solved:
                    continue
                for index, key_char in enumerate(question.key):
                    if (
                        _to_lower_ascii(key_char) == ch
                        and index < len(question.shown)
                        and question.shown[index] == "_"
                    ):
                        question.shown[index] = key_char
                        opened = True
            if _is_ascii_alpha_num(ch):
                session.opened_letters.add(ch)
            if not session.free_mode:
                self._advance_turn(session)
            tip = "已开出该字母（全题同步）" if opened else "该字母不存在或已全部打开"
            await self.ctx.bot.send(tip + "\n" + await self._render_board(session, meta), meta)
            return

        if lower_cmd.startswith("guess ") or cmd.startswith("猜 "):
            if not session.started:
                return
            if not session.free_mode and not self._in_session(session, uid):
                await self.ctx.bot.send("普通模式下需先加入游戏（*kai join）后才能猜题。", meta)
                return
            if lower_cmd.startswith("guess "):
                body = trim(cmd[len("guess ") :])
            else:
                body = trim(cmd[len("猜 ") :])
            row, answer = _parse_row_and_answer(body)
            row -= 1
            if row < 0 or row >= len(session.questions) or not answer:
                await self.ctx.bot.send("用法: *kai guess <row> <answer>", meta)
                return
            question = session.questions[row]
            if question.solved:
                await self.ctx.bot.send("该题已解。", meta)
                return

            normalized = _norm_answer(answer)
            solved = any(
                normalized == _norm_answer(candidate) for candidate in question.accepted_answers
            )
            if solved:
                question.solved = True
                question.shown = list(question.key)
                question.solved_by = uid
                session.scores[uid] = session.scores.get(uid, 0) + 1
                await self.ctx.bot.send(f"回答正确！第 {row + 1} 题答案：{question.answer}", meta)
                if self._all_solved(session):
                    await self.ctx.bot.send(await self._render_scoreboard(session, meta), meta)
                    self.sessions.pop(group_id, None)
                    await self.ctx.bot.send("全部题目已猜完，游戏结束。", meta)
                    return
            else:
                await self._react_or_reply(meta, "424", "回答错误。")
            await self.ctx.bot.send(await self._render_board(session, meta), meta)
            return

        # Unrecognized commands are silently ignored (the session was already
        # created/updated above, matching the C++ flow).


PLUGIN = GuessLetterPlugin
