"""Time-pattern reminders (port of ``informer``).

Commands
--------
``inform.add [wday-]hh[:mm] message``, ``inform.del id``, ``inform.list`` and
``inform.help`` keep the original replies. Reminders are stored per chat
(private user or group) in ``data/plugins/informer/informer.json`` as the
original list of ``{"id", "1", "2", "3"}`` records.

Reminder loop
-------------
The C++ plugin is polled by the core 500 ms timer. Here ``setup`` registers
``ctx.every(0.5, ...)``. Every tick formats the current local time as
``wday-hh:mm:ss`` (``wday`` = 0 for Sunday, like ``tm_wday``) and full-matches
it against the regex built from the pattern supplied at ``inform.add`` time.
A reminder that matches is sent once and is not sent again until the time no
longer matches. ``ctx.runtime.now()`` supplies the clock, so the configured
bot timezone is honoured and tests can monkeypatch ``runtime.now``.

Safety fixes over C++
--------------------
* ``inform.del`` validates the id: the C++ original erased an out-of-range
  iterator (crash / undefined behaviour). Invalid ids now reply
  ``Invalid id: <id>`` and leave the list untouched.
* Malformed records or invalid regexes in the state file are skipped with a
  warning instead of crashing the plugin; an invalid JSON file is reported by
  ``reload_state`` while the previous reminders stay active.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin, PluginContext
from shinxbot.cq import my_string_to_uint64, trim

STATE_FILENAME = "informer.json"
TIMER_INTERVAL = 0.5

INFORM_HELP = (
    "inform.list 列出当前消息\n"
    "inform.add [wday-]hh[:mm] message "
    "加入一条提醒消息，其中hh,mm可为*或不填默认0\n"
    "inform.del id 删除"
)
_EMPTY_MESSAGE_HINT = "请输入提醒内容。格式: inform.add [wday-]hh[:mm] message"
_ADDED_TEXT = "Added."
_INVALID_TIME_TEXT = "Invalid time pattern."

_WHITESPACE = " \t\r\n\v\f"
_INT32_MIN = -(1 << 31)
_INT32_MAX = (1 << 31) - 1
_UINT64_MAX = (1 << 64) - 1


@dataclass
class _Reminder:
    informed: bool
    pattern: str
    message: str
    compiled: re.Pattern[str]


def _stoi(text: str) -> int | None:
    """Parse like ``std::stoi``: leading whitespace, sign, digits, trailing ignored."""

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
    if negative:
        value = -value
    if value < _INT32_MIN or value > _INT32_MAX:
        return None
    return value


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return False


def _coerce_uint(value: Any) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value if 0 <= value <= _UINT64_MAX else None
    if isinstance(value, float):
        if value.is_integer() and 0 <= value <= _UINT64_MAX:
            return int(value)
        return None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed <= _UINT64_MAX else None
    return None


def parse_time_pattern(time_input: str) -> tuple[bool, str]:
    """Port of ``informer::isValidTime`` returning ``(valid, regex)``.

    Accepts ``[wday-]hh[:mm]`` where ``wday`` is 1..7 (7 means Sunday, i.e.
    ``wday % 7``), ``*``/absent weekday means any day, and each time component
    may be ``*`` or a number. Seconds are always ``00``.
    """

    wday = -1
    rest = time_input
    if "-" in time_input:
        wday_text, rest = time_input.split("-", 1)
        if wday_text == "*":
            wday = -1
        else:
            parsed = _stoi(wday_text)
            if parsed is None or parsed <= 0 or parsed >= 8:
                return False, ""
            wday = parsed

    parts = rest.split(":")
    # std::getline does not produce a trailing empty field after a final ':'.
    if rest.endswith(":") and parts and parts[-1] == "":
        parts.pop()
    if len(parts) < 1 or len(parts) > 2:
        return False, ""

    def valid_component(component: str, low: int, high: int) -> bool:
        if component == "*":
            return True
        value = _stoi(component)
        return value is not None and low <= value <= high

    if not valid_component(parts[0], 0, 23):
        return False, ""
    if len(parts) >= 2 and not valid_component(parts[1], 0, 59):
        return False, ""

    pieces: list[str] = []
    pieces.append(r"\d+(-)" if wday == -1 else f"{wday % 7}(-)")
    for index, part in enumerate(parts):
        if index:
            pieces.append(":")
        if part == "*":
            pieces.append(r"\d+")
        else:
            value = _stoi(part)
            if value is None:  # validated above; defensive
                return False, ""
            pieces.append(f"{value:02d}")
    for index in range(len(parts), 3):
        if index:
            pieces.append(":")
        pieces.append("00")
    return True, "".join(pieces)


class Informer(Plugin):
    name = "informer"
    version = "2.0.0"
    description = "定时提醒（inform.add/del/list/help，500ms 匹配本地时间）"
    kind = "function"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._reminders: dict[int, list[_Reminder]] = {}

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        try:
            self._reminders = self._read_state()
        except (OSError, ValueError) as exc:
            self.ctx.logger.warning(f"无法读取 {STATE_FILENAME}: {exc}；以空提醒启动")
            self._reminders = {}
        # Callback exceptions are logged and reported to operators by
        # PluginContext.every; the loop keeps running.
        self.ctx.every(TIMER_INTERVAL, self._check_inform)

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        # Parse first, assign afterwards: an invalid file keeps old reminders.
        self._reminders = self._read_state()
        return True

    # ---------------------------------------------------------------- helpers
    def _now(self) -> datetime:
        runtime = getattr(self.ctx, "runtime", None)
        now = getattr(runtime, "now", None)
        if callable(now):
            return now()
        return datetime.now()

    @staticmethod
    def _key_for_meta(meta: MsgMeta) -> int:
        if meta.message_type == "private":
            return int(meta.user_id) << 1
        return (int(meta.group_id) << 1) + 1

    @staticmethod
    def _meta_for_key(key: int) -> MsgMeta:
        if key & 1:
            return MsgMeta("group", 0, key >> 1, 0)
        return MsgMeta("private", key >> 1, 0, 0)

    # ---------------------------------------------------------------- storage
    def _read_state(self) -> dict[int, list[_Reminder]]:
        raw = self.ctx.load_data(STATE_FILENAME, [])
        reminders: dict[int, list[_Reminder]] = {}
        if not isinstance(raw, list):
            self.ctx.logger.warning(f"{STATE_FILENAME} 顶层不是数组，忽略其内容")
            return reminders
        for item in raw:
            if not isinstance(item, dict):
                continue
            key = _coerce_uint(item.get("id"))
            if key is None:
                self.ctx.logger.warning("忽略缺少有效 id 的提醒记录")
                continue
            pattern = item.get("2")
            message = item.get("3")
            if not isinstance(pattern, str):
                pattern = ""
            if not isinstance(message, str):
                message = ""
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                self.ctx.logger.warning(f"忽略无效的提醒正则 {pattern!r}: {exc}")
                continue
            reminders.setdefault(key, []).append(
                _Reminder(
                    informed=_as_bool(item.get("1")),
                    pattern=pattern,
                    message=message,
                    compiled=compiled,
                )
            )
        return reminders

    def _save_state(self) -> None:
        items: list[dict[str, Any]] = []
        for key in sorted(self._reminders):
            for entry in self._reminders[key]:
                items.append(
                    {
                        "id": key,
                        "1": bool(entry.informed),
                        "2": entry.pattern,
                        "3": entry.message,
                    }
                )
        self.ctx.save_data(STATE_FILENAME, items)

    # ------------------------------------------------------------------ timer
    async def _check_inform(self) -> None:
        now = self._now()
        tm_wday = (now.weekday() + 1) % 7  # 0 = Sunday, like tm_wday
        current = f"{tm_wday}-{now.hour:02d}:{now.minute:02d}:{now.second:02d}"
        for key in sorted(self._reminders):
            entries = self._reminders.get(key)
            if not entries:
                continue
            for entry in list(entries):
                if entry.compiled.fullmatch(current) is None:
                    entry.informed = True
                    continue
                if not entry.informed:
                    continue
                # Mark before awaiting so overlapping ticks cannot double-send.
                entry.informed = False
                try:
                    await self.ctx.bot.send(entry.message, self._meta_for_key(key))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    entry.informed = True
                    self.ctx.logger.warning(f"发送提醒失败: {exc!r}")

    # --------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = trim(message.text)
        if not text.startswith("inform."):
            return
        body = trim(text[7:]) if len(text) > 7 else ""
        if body.startswith("add"):
            await self._add(trim(body[3:]), meta)
            return
        if body.startswith("del"):
            await self._del(trim(body[3:]), meta)
            return
        if body == "list":
            await self.ctx.bot.send(self._inform_list(meta), meta)
            return
        await self.ctx.bot.send(INFORM_HELP, meta)

    async def _add(self, args: str, meta: MsgMeta) -> None:
        tokens = args.split(maxsplit=1)
        input_time = tokens[0] if tokens else ""
        input_message = trim(args[len(input_time) :])
        if not input_message:
            await self.ctx.bot.send(_EMPTY_MESSAGE_HINT, meta)
            return
        valid, pattern = parse_time_pattern(input_time)
        if not valid:
            await self.ctx.bot.send(_INVALID_TIME_TEXT, meta)
            return
        try:
            compiled = re.compile(pattern)
        except re.error:
            await self.ctx.bot.send(_INVALID_TIME_TEXT, meta)
            return
        key = self._key_for_meta(meta)
        self._reminders.setdefault(key, []).append(
            _Reminder(True, pattern, input_message, compiled)
        )
        await self.ctx.bot.send(_ADDED_TEXT, meta)
        self._save_state()

    async def _del(self, args: str, meta: MsgMeta) -> None:
        ident = my_string_to_uint64(args)
        key = self._key_for_meta(meta)
        entries = self._reminders.get(key)
        if entries is None or ident >= len(entries):
            # The C++ original erased begin() + id without a bounds check.
            await self.ctx.bot.send(f"Invalid id: {ident}", meta)
            return
        del entries[ident]
        if not entries:
            self._reminders.pop(key, None)
        await self.ctx.bot.send(f"Deleted id: {ident}", meta)
        self._save_state()

    def _inform_list(self, meta: MsgMeta) -> str:
        entries = self._reminders.get(self._key_for_meta(meta), [])
        return "".join(
            f"[{index}] Time: {entry.pattern} msg: {entry.message}\n"
            for index, entry in enumerate(entries)
        )

    # ------------------------------------------------------------------- help
    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        return "定时提醒。详情 inform.help"


PLUGIN = Informer

__all__ = ["PLUGIN", "Informer", "parse_time_pattern"]
