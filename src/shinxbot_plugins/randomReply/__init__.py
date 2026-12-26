"""Default ``randomReply`` (automatic reply) function plugin.

Configuration lives in ``config/plugins/randomReply/randomReply.json`` as a
JSON array of ``{"userid": <int>, "poss": <0..100>, "msg": "<text>"}`` objects
(legacy filename kept from the C++ plugin).  Messages from a configured user
are answered with the stored text with probability ``poss`` percent.

Commands (parsed from the trimmed message's first whitespace token):
``rp.add <userid> <possibility> <message>``, ``rp.del <userid>``,
``rp.list``.  Management requires bot operator or group administrator in the
current group; ``rp.list`` intentionally keeps the reference permission
quirks: in a group every caller may list configured users who are members of
that group (filtered), while in private only bot operators may list anything.
"""

from __future__ import annotations

import random
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import my_string_to_uint64, trim

__all__ = [
    "CONFIG_FILENAME",
    "PLUGIN",
    "RandomReply",
    "PUBLIC_HELP",
    "GROUP_ADMIN_HELP",
]

CONFIG_FILENAME = "randomReply.json"

PUBLIC_HELP = (
    "Automatic Reply Bot:\n"
    "- Replies are triggered automatically when a message is received "
    "from the specified user."
)
GROUP_ADMIN_HELP = (
    "Automatic Reply Bot:\n"
    "- Add a reply: rp.add <userid> <possibility in %> <message>\n"
    "- Delete a reply: rp.del <userid>\n"
    "- List replies: rp.list\n"
    "- Replies are triggered automatically when a message is received from "
    "the specified user."
)

ADD_FORMAT_ERROR = (
    "Invalid command format. Use: rp.add userid possibility message, "
    "where possibility is in percentage"
)
DEL_FORMAT_ERROR = "Invalid command format. Use: rp.del <userid>"
POSSIBILITY_ERROR = "Possibility must be between 0 and 100."
ADD_SUCCESS = "Reply added successfully."
DEL_SUCCESS = "Reply removed successfully."
GROUP_LIST_HEADER = "Replies for users in this group:\n"
ALL_LIST_HEADER = "All configured replies:\n"
LIST_DENIED = "You do not have permission to view this list."

_ASCII_WS = " \t\r\n\v\f"


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if text:
            try:
                return int(text)
            except ValueError:
                return None
    return None


def _split_add_args(args: str) -> tuple[str, str, str] | None:
    """Emulate ``arg_iss >> uid_s >> possibility_s; getline(...)``."""

    length = len(args)

    def skip(index: int) -> int:
        while index < length and args[index] in _ASCII_WS:
            index += 1
        return index

    index = skip(0)
    start = index
    while index < length and args[index] not in _ASCII_WS:
        index += 1
    if start == index:
        return None
    uid_token = args[start:index]
    index = skip(index)
    start = index
    while index < length and args[index] not in _ASCII_WS:
        index += 1
    if start == index:
        return None
    possibility_token = args[start:index]
    message = trim(args[index:])
    return uid_token, possibility_token, message


class RandomReply(Plugin):
    name = "randomReply"
    version = "1.0.0"
    description = "自动回复机器人"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        # user_id -> (possibility percentage, reply text)
        self._replies: dict[int, tuple[int, str]] = {}
        # Injectable RNG object; defaults to the ``random`` module itself.
        self._rng: Any = random

    # ----------------------------------------------------------- persistence
    @staticmethod
    def _parse_entries(data: Any) -> dict[int, tuple[int, str]]:
        entries: dict[int, tuple[int, str]] = {}
        if not isinstance(data, list):
            return entries
        for raw in data:
            if not isinstance(raw, dict):
                continue
            user_id = _coerce_int(raw.get("userid"))
            if user_id is None or user_id <= 0:
                continue
            if user_id in entries:
                continue  # C++ emplace keeps the first occurrence
            possibility = _coerce_int(raw.get("poss", 0))
            if possibility is None:
                possibility = 0
            possibility = max(0, min(100, possibility))
            message = raw.get("msg", "")
            if not isinstance(message, str):
                message = "" if message is None else str(message)
            entries[user_id] = (possibility, message)
        return entries

    def _load(self) -> None:
        try:
            data = self.ctx.load_config([], CONFIG_FILENAME)
        except Exception as exc:
            self.ctx.logger.warning(f"failed to load randomReply config: {exc}")
            data = []
        self._replies = self._parse_entries(data)

    def _save(self) -> None:
        payload = [
            {"userid": user_id, "poss": possibility, "msg": message}
            for user_id, (possibility, message) in sorted(self._replies.items())
        ]
        self.ctx.save_config(payload, CONFIG_FILENAME)

    async def setup(self) -> None:
        self._load()

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        self._load()
        return True

    async def teardown(self) -> None:
        self._replies.clear()

    # ------------------------------------------------------------- helpers
    async def _can_manage(self, meta: MsgMeta) -> bool:
        # C++ evaluates is_group_op(...) first (including the OneBot lookup)
        # before OR-ing the bot-operator check, even for rp.list/auto replies.
        try:
            is_group_admin = bool(await self.ctx.bot.is_group_admin(meta.group_id, meta.user_id))
        except Exception as exc:
            self.ctx.logger.warning(f"failed to query group role: {exc}")
            is_group_admin = False
        return is_group_admin or self.ctx.bot.is_op(meta.user_id)

    def _roll(self) -> int:
        return int(self._rng.randrange(100))

    @staticmethod
    def _format_entry(user_id: int, possibility: int, message: str) -> str:
        return f"User ID: {user_id} | Probability: {possibility}% | Message: {message}\n"

    # -------------------------------------------------------------- commands
    async def _handle_del(self, args: str, meta: MsgMeta, can_manage: bool) -> None:
        if not can_manage:
            return
        user_id = my_string_to_uint64(args)
        if user_id == 0:
            await self.ctx.bot.send(DEL_FORMAT_ERROR, meta)
            return
        self._replies.pop(user_id, None)
        self._save()
        await self.ctx.bot.send(DEL_SUCCESS, meta)

    async def _handle_add(self, args: str, meta: MsgMeta, can_manage: bool) -> None:
        if not can_manage:
            return
        parsed = _split_add_args(args)
        if parsed is None:
            await self.ctx.bot.send(ADD_FORMAT_ERROR, meta)
            return
        uid_token, possibility_token, reply_message = parsed
        user_id = my_string_to_uint64(uid_token)
        possibility = my_string_to_uint64(possibility_token)
        if user_id == 0 or reply_message == "":
            await self.ctx.bot.send(ADD_FORMAT_ERROR, meta)
            return
        if possibility > 100:
            await self.ctx.bot.send(POSSIBILITY_ERROR, meta)
            return
        self._replies[user_id] = (possibility, reply_message)
        self._save()
        await self.ctx.bot.send(ADD_SUCCESS, meta)

    async def _handle_list(self, meta: MsgMeta) -> None:
        if meta.message_type == "group":
            lines: list[str] = []
            for user_id, (possibility, message) in sorted(self._replies.items()):
                try:
                    is_member = await self.ctx.bot.is_group_member(meta.group_id, user_id)
                except Exception as exc:
                    self.ctx.logger.warning(f"failed to query group members: {exc}")
                    is_member = False
                if is_member:
                    lines.append(self._format_entry(user_id, possibility, message))
            # The reference deliberately sends nothing when the filtered list
            # has no entries (not even the header or a permission error).
            if not lines:
                return
            await self.ctx.bot.send(GROUP_LIST_HEADER + "".join(lines), meta)
            return
        if self.ctx.bot.is_op(meta.user_id):
            lines = [
                self._format_entry(user_id, possibility, message)
                for user_id, (possibility, message) in sorted(self._replies.items())
            ]
            await self.ctx.bot.send(ALL_LIST_HEADER + "".join(lines), meta)
            return
        await self.ctx.bot.send(LIST_DENIED, meta)

    # --------------------------------------------------------------- message
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        raw = message.text
        if not (raw.startswith("rp.") or meta.user_id in self._replies):
            return

        normalized = trim(raw)
        pieces = normalized.split(None, 1) if normalized else []
        cmd = pieces[0] if pieces else ""
        args = trim(pieces[1]) if len(pieces) > 1 else ""
        can_manage = await self._can_manage(meta)

        if cmd == "rp.del":
            await self._handle_del(args, meta, can_manage)
            return
        if cmd == "rp.add":
            await self._handle_add(args, meta, can_manage)
            return
        if cmd == "rp.list":
            await self._handle_list(meta)
            return

        entry = self._replies.get(meta.user_id)
        if entry is not None and self._roll() < entry[0]:
            await self.ctx.bot.send(entry[1], meta)

    # ------------------------------------------------------------------ meta
    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        level_value = getattr(level, "value", level)
        if (
            level_value == HelpLevel.GROUP_ADMIN.value
            and meta is not None
            and meta.message_type == "group"
        ):
            try:
                is_admin = await self.ctx.bot.is_group_admin(meta.group_id, meta.user_id)
            except Exception:
                is_admin = False
            if is_admin:
                return GROUP_ADMIN_HELP
        return PUBLIC_HELP


PLUGIN = RandomReply
