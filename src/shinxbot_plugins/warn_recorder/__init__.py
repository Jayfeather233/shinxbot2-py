"""Per-group user warning recorder (port of ``warn_recorder``).

Keeps the original triggers and templates:
``/warn [qq] [msg]``, ``/warn.clear [qq]``, ``/warn.del [qq] [index]``. Only
group administrators may use them (``is_group_admin``, like the C++ plugin).
Warnings are stored per group/user in ``data/plugins/warn_recorder/warns.json``
as ``{"<group>": {"<user>": ["reason", ...]}}`` and reloaded by
``reload_state``.

Safety fixes over the C++ original
----------------------------------
* ``/warn.del`` validates the index before erasing; negative, zero,
  out-of-range and non-numeric indices reply with the original error text
  instead of invoking undefined behaviour.
* A missing ``]`` in the ``[CQ:at,...]`` form replies with the format hint
  instead of reading past the end of the string.
* Malformed entries in the state file are skipped instead of failing the
  whole load; an invalid JSON file is reported by ``reload_state`` and keeps
  the previous in-memory warnings.
"""

from __future__ import annotations

import re
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin, PluginContext
from shinxbot.cq import my_string_to_uint64, trim

STATE_FILENAME = "warns.json"

_WARN_USAGE = "参数错误。请使用 /warn [qq] [msg] 格式"
_CLEAR_USAGE = "参数错误。请使用 /warn.clear [qq] 格式"
_DEL_USAGE = "参数错误。请使用 /warn.del [qq] [index] 格式"
_INDEX_OUT_OF_RANGE = "参数错误。索引超出范围"
_CLEARED_TEXT = "已清除该用户的警告记录"
_DELETED_TEXT = "已删除该条警告记录"

_UINT64_MAX = (1 << 64) - 1
_ULONG_MAX = _UINT64_MAX  # stoul is 64-bit on the supported platforms
_UINT_KEY_RE = re.compile(r"^[ \t\r\n\v\f]*\+?([0-9]+)")
_WHITESPACE = " \t\r\n\v\f"


def _parse_uint_key(key: Any) -> int | None:
    """Parse a JSON object key like ``std::stoull`` does; ``None`` on error."""

    if not isinstance(key, str):
        return None
    match = _UINT_KEY_RE.match(key)
    if match is None:
        return None
    value = int(match.group(1))
    return value if value <= _UINT64_MAX else None


def _parse_stoul(text: str) -> int | None:
    """Parse an index like ``std::stoul`` (prefix parse, 64-bit range).

    Returns ``None`` when no number can be parsed (the C++ code catches the
    exception and replies with the usage hint). Negative values wrap modulo
    2**64 exactly like ``std::stoul``.
    """

    index = 0
    length = len(text)
    while index < length and text[index] in _WHITESPACE:
        index += 1
    negative = False
    if index < length and text[index] in "+-":
        negative = text[index] == "-"
        index += 1
    start = index
    while index < length and "0" <= text[index] <= "9":
        index += 1
    if index == start:
        return None
    value = int(text[start:index])
    if value > _ULONG_MAX:
        return None
    modulus = _ULONG_MAX + 1
    if negative:
        return (-value) % modulus
    return value


def _split_subcommand(command: str) -> tuple[str, str]:
    """Emulate ``iss >> subcmd; getline(iss, args); args = trim(args)``."""

    length = len(command)
    index = 0
    while index < length and command[index] in _WHITESPACE:
        index += 1
    start = index
    while index < length and command[index] not in _WHITESPACE:
        index += 1
    subcmd = command[start:index]
    end = command.find("\n", index)
    if end < 0:
        end = length
    return subcmd, trim(command[index:end])


def _record_to_string(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return None


class WarnRecorder(Plugin):
    name = "warn_recorder"
    version = "2.0.0"
    description = "群用户警告记录（/warn、/warn.clear、/warn.del，群管理员专用）"
    kind = "function"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._warns: dict[int, dict[int, list[str]]] = {}

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        try:
            self._warns = self._read_state()
        except (OSError, ValueError) as exc:
            self.ctx.logger.warning(f"无法读取 {STATE_FILENAME}: {exc}；以空记录启动")
            self._warns = {}

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        # Assign only after a fully successful parse so a corrupt file keeps
        # the previous in-memory records; the caller receives the error.
        self._warns = self._read_state()
        return True

    # ---------------------------------------------------------------- storage
    def _read_state(self) -> dict[int, dict[int, list[str]]]:
        raw = self.ctx.load_data(STATE_FILENAME, {})
        warns: dict[int, dict[int, list[str]]] = {}
        if not isinstance(raw, dict):
            self.ctx.logger.warning(f"{STATE_FILENAME} 顶层不是对象，忽略其内容")
            return warns
        for group_key, group_value in raw.items():
            group_id = _parse_uint_key(group_key)
            if group_id is None or not isinstance(group_value, dict):
                continue
            group: dict[int, list[str]] = {}
            for user_key, user_value in group_value.items():
                user_id = _parse_uint_key(user_key)
                if user_id is None or not isinstance(user_value, list):
                    continue
                records: list[str] = []
                for item in user_value:
                    text = _record_to_string(item)
                    if text is not None:
                        records.append(text)
                group[user_id] = records
            warns[group_id] = group
        return warns

    def _save_state(self) -> None:
        payload: dict[str, dict[str, list[str]]] = {}
        for group_id in sorted(self._warns):
            payload[str(group_id)] = {
                str(user_id): list(records)
                for user_id, records in sorted(self._warns[group_id].items())
            }
        self.ctx.save_data(STATE_FILENAME, payload)

    # --------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = trim(message.text)
        if not text.startswith("/warn"):
            return
        if not await self.ctx.bot.is_group_admin(meta.group_id, meta.user_id):
            return
        await self._process_warn(text, meta)

    async def _process_warn(self, text: str, meta: MsgMeta) -> None:
        if len(text) < 5:
            await self.ctx.bot.send(_WARN_USAGE, meta)
            return
        body = trim(text[5:])
        if not body:
            await self.ctx.bot.send(_WARN_USAGE, meta)
            return
        if body[0] == ".":
            await self._process_command(body[1:], meta)
            return

        space_pos = body.find(" ")
        if space_pos < 0:
            if body[0] != "[":
                await self.ctx.bot.send(_WARN_USAGE, meta)
                return
            space_pos = body.find("]")
            if space_pos < 0:
                # The C++ original reads past the end of the string here.
                await self.ctx.bot.send(_WARN_USAGE, meta)
                return
        user_id = my_string_to_uint64(body[:space_pos])
        if user_id == 0:
            await self.ctx.bot.send(_WARN_USAGE, meta)
            return
        reason = trim(body[space_pos + 1 :])

        group = self._warns.setdefault(meta.group_id, {})
        records = group.setdefault(user_id, [])
        records.append(reason)
        self._save_state()
        snapshot = list(records)

        name = await self.ctx.bot.get_username(user_id, meta.group_id)
        lines = [f"已警告 {name} {len(snapshot)} 次"]
        lines.extend(f"{index}. {item}" for index, item in enumerate(snapshot, 1))
        await self.ctx.bot.send("\n".join(lines) + "\n", meta)

    async def _process_command(self, command: str, meta: MsgMeta) -> None:
        subcmd, args = _split_subcommand(command)
        if subcmd == "clear":
            await self._command_clear(args, meta)
        elif subcmd == "del":
            await self._command_del(args, meta)
        # Unknown ``/warn.<sub>`` commands are silently ignored, as in C++.

    async def _command_clear(self, args: str, meta: MsgMeta) -> None:
        user_id = my_string_to_uint64(args)
        if user_id == 0:
            await self.ctx.bot.send(_CLEAR_USAGE, meta)
            return
        self._warns.setdefault(meta.group_id, {}).pop(user_id, None)
        self._save_state()
        await self.ctx.bot.send(_CLEARED_TEXT, meta)

    async def _command_del(self, payload: str, meta: MsgMeta) -> None:
        if not payload:
            await self.ctx.bot.send(_DEL_USAGE, meta)
            return
        space_pos = payload.find(" ")
        if space_pos < 0:
            if payload[0] != "[":
                await self.ctx.bot.send(_DEL_USAGE, meta)
                return
            space_pos = payload.find("]")
            if space_pos < 0:
                await self.ctx.bot.send(_DEL_USAGE, meta)
                return
        user_id = my_string_to_uint64(payload[:space_pos])
        if user_id == 0:
            await self.ctx.bot.send(_DEL_USAGE, meta)
            return
        raw_index = _parse_stoul(payload[space_pos + 1 :])
        if raw_index is None:
            await self.ctx.bot.send(_DEL_USAGE, meta)
            return
        records = self._warns.setdefault(meta.group_id, {}).setdefault(user_id, [])
        # ``std::stoul(...) - 1``: zero wraps to SIZE_MAX, i.e. out of range.
        if raw_index == 0 or raw_index - 1 >= len(records):
            await self.ctx.bot.send(_INDEX_OUT_OF_RANGE, meta)
            return
        del records[raw_index - 1]
        self._save_state()
        await self.ctx.bot.send(_DELETED_TEXT, meta)

    # ------------------------------------------------------------------- help
    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        if (
            level == HelpLevel.GROUP_ADMIN
            and meta is not None
            and meta.message_type == "group"
            and await self.ctx.bot.is_group_admin(meta.group_id, meta.user_id)
        ):
            return "用户警告记录。管理使用 /warn qq msg"
        return "用户警告记录。"


PLUGIN = WarnRecorder

__all__ = ["PLUGIN", "WarnRecorder"]
