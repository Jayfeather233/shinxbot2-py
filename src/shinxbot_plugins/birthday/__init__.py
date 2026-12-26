"""Group birthday / date reminders (port of ``birthday``).

Commands (group messages starting with ``date.``)
------------------------------------------------
``date.help``, ``date.add MMDD event``, ``date.list``, ``date.send`` for
members; ``date.del event``, ``date.inf.add days``, ``date.inf.del days`` and
``date.inf.list`` (list is public) keep the original replies and permissions
(bot OP or group owner/admin for changes). The public/admin help texts and all
templates are unchanged.

State
-----
``config/plugins/birthday/birthday.json`` is a JSON object mapping group ids
to ``[{"who", "mm", "dd"}, ...]`` (sorted by month/day on insertion) plus the
``"0"`` key holding the sorted list of reminder lead days. Invalid calendar
dates (month outside 1..12, day 0, Feb 30, ...) are refused like the original
``check_valid_date`` (Feb 29 is accepted).

Reminders
---------
The C++ module is polled by the core 500 ms timer. ``ctx.every(0.5, ...)`` is
registered here. During the midnight hour (local time from
``ctx.runtime.now()``) all groups are notified once per midnight: each group
with a birthday today gets ``今天的特殊日子！`` and birthdays whose distance in
days is listed in the reminder interval get ``接下来的日子：`` with
``还有 N 天！`` lines. ``date.send`` sends the same report for the current
group only. The distance calculation reproduces the C++ ``date_between``
(wrapping past New Year and the non-leap February adjustment). The clock is
read through ``_now()`` (``runtime.now()`` when available) so tests can
monkeypatch it deterministically.

Robustness fixes over C++
-------------------------
* Non-numeric state keys, malformed records and invalid stored dates are
  skipped with a warning instead of crashing list/send.
* A corrupt ``birthday.json`` is logged at startup; ``reload_state`` raises so
  the reload command reports the failure and the old in-memory state remains.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin, PluginContext
from shinxbot.cq import my_string_to_int64, trim

CONFIG_FILENAME = "birthday.json"
TIMER_INTERVAL = 0.5

_MAX_MMDAY = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_WHITESPACE = " \t\r\n\v\f"
_INT32_MIN = -(1 << 31)
_INT32_MAX = (1 << 31) - 1
_UINT64_MAX = (1 << 64) - 1
_UINT_KEY_RE = re.compile(r"^[ \t\r\n\v\f]*\+?([0-9]+)")

_PUBLIC_HELP = "日期提醒帮助\ndate.help\ndate.add MMDD event\ndate.list\ndate.send"
_ADMIN_HELP = (
    _PUBLIC_HELP
    + "\n"
    + "date.del event\n"
    + "date.inf.add days\n"
    + "date.inf.del days\n"
    + "date.inf.list"
)
_ADMIN_ONLY_TEXT = "只有管理员可以哦"
_UNKNOWN_COMMAND = "未知命令，请使用 date.help 查看帮助"
_PUBLIC_DESCRIPTION = "日期提醒：记录群事件并定期提醒。帮助：date.help"
_ADMIN_DESCRIPTION = "日期提醒（管理员可配置删除与提醒周期）。帮助：date.help"


@dataclass
class _Birthday:
    who: str
    mm: int
    dd: int


def _stoi(text: str) -> int | None:
    """Parse like ``std::stoi`` (leading whitespace, sign, prefix digits)."""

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


def _json_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        return _stoi(value)
    return None


def _json_str(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def _parse_id_key(key: Any) -> int | None:
    if not isinstance(key, str):
        return None
    match = _UINT_KEY_RE.match(key)
    if match is None:
        return None
    value = int(match.group(1))
    return value if value <= _UINT64_MAX else None


def _is_leap(year: int) -> bool:
    return year % 400 == 0 or (year % 4 == 0 and year % 100 != 0)


def check_valid_date(month: int, day: int) -> bool:
    return 0 < month < 13 and 0 < day <= _MAX_MMDAY[month - 1]


def date_between(start: tuple[int, int], end: tuple[int, int], year: int) -> int:
    """Days from ``start`` to ``end`` as in the C++ ``date_between``.

    ``start``/``end`` are ``(month, day)`` pairs; if ``start`` is after ``end``
    the count wraps over New Year and includes February of the target year.
    """

    start_month, start_day = start
    end_month, end_day = end
    if start_month > end_month or (start_month == end_month and start_day > end_day):
        return date_between(start, (12, 31), year) + date_between((1, 1), end, year + 1) + 1
    total = 0
    for month in range(start_month, end_month):
        total += _MAX_MMDAY[month - 1]
        if month == 2 and not _is_leap(year):
            total -= 1
    total += end_day - start_day
    return total


def _split_command_line(text: str) -> tuple[str, str]:
    """Emulate ``iss >> command; getline(iss, args); args = trim(args)``."""

    length = len(text)
    index = 0
    while index < length and text[index] in _WHITESPACE:
        index += 1
    start = index
    while index < length and text[index] not in _WHITESPACE:
        index += 1
    command = text[start:index]
    end = text.find("\n", index)
    if end < 0:
        end = length
    return command, trim(text[index:end])


class Birthday(Plugin):
    name = "birthday"
    version = "2.0.0"
    description = "群日期提醒（date.* 命令，午夜自动提醒与提前 N 天提示）"
    kind = "function"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)
        self._birthdays: dict[int, list[_Birthday]] = {}
        self._inform_interval: set[int] = set()
        self._has_sent = True

    # ------------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        try:
            self._load_config()
        except (OSError, ValueError) as exc:
            self.ctx.logger.warning(f"无法读取 {CONFIG_FILENAME}: {exc}；以空数据启动")
            self._birthdays = {}
            self._inform_interval = set()
        self.ctx.every(TIMER_INTERVAL, self._check_date)

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        # Raises on invalid JSON (old state stays); valid-but-odd records are
        # skipped inside _load_config.
        self._load_config()
        return True

    def _now(self) -> datetime:
        runtime = getattr(self.ctx, "runtime", None)
        now = getattr(runtime, "now", None)
        if callable(now):
            return now()
        return datetime.now()

    # ---------------------------------------------------------------- storage
    def _load_config(self) -> None:
        data = self.ctx.load_config({}, CONFIG_FILENAME)
        birthdays: dict[int, list[_Birthday]] = {}
        intervals: set[int] = set()
        if not isinstance(data, dict):
            self.ctx.logger.warning(f"{CONFIG_FILENAME} 顶层不是对象，忽略其内容")
            self._birthdays = birthdays
            self._inform_interval = intervals
            return
        for key, value in data.items():
            group_id = _parse_id_key(key)
            if group_id is None:
                self.ctx.logger.warning(f"忽略非数字的日期提醒分组键: {key!r}")
                continue
            if not isinstance(value, list):
                continue
            if group_id == 0:
                for item in value:
                    number = _json_int(item)
                    if number is not None:
                        intervals.add(number)
                continue
            entries = birthdays.setdefault(group_id, [])
            for item in value:
                if not isinstance(item, dict):
                    continue
                month = _json_int(item.get("mm"))
                day = _json_int(item.get("dd"))
                entries.append(
                    _Birthday(
                        who=_json_str(item.get("who")),
                        mm=month if month is not None else 0,
                        dd=day if day is not None else 0,
                    )
                )
        self._birthdays = birthdays
        self._inform_interval = intervals

    def _save_config(self) -> None:
        payload: dict[str, Any] = {}
        for group_id in sorted(self._birthdays):
            payload[str(group_id)] = [
                {"mm": item.mm, "dd": item.dd, "who": item.who}
                for item in self._birthdays[group_id]
            ]
        payload["0"] = sorted(self._inform_interval)
        self.ctx.save_config(payload, CONFIG_FILENAME)

    # ------------------------------------------------------------------ timer
    async def _check_date(self) -> None:
        now = self._now()
        if now.hour == 0:
            if self._has_sent:
                return
            await self._send_upcoming_msg(now, 0)
            self._has_sent = True
        else:
            self._has_sent = False

    async def _safe_send(self, text: str, meta: MsgMeta) -> None:
        try:
            await self.ctx.bot.send(text, meta)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.warning(f"发送日期提醒失败: {exc!r}")

    async def _send_upcoming_msg(self, now: datetime, group_idx: int = 0) -> None:
        month = now.month
        day = now.day
        year = now.year
        # Snapshot state so a concurrent date.add/date.del/reload while a
        # send is awaiting cannot change or remove the group being reported.
        birthdays_by_group = {group_id: list(items) for group_id, items in self._birthdays.items()}
        intervals = set(self._inform_interval)
        for group_id in sorted(birthdays_by_group):
            if group_idx != 0 and group_idx != group_id:
                continue
            birthdays = birthdays_by_group[group_id]
            today_parts: list[str] = []
            nearest1: list[_Birthday] = []
            nearest2: list[_Birthday] = []
            for item in birthdays:
                if not check_valid_date(item.mm, item.dd):
                    self.ctx.logger.warning(
                        f"忽略无效生日日期: {item.who} {item.mm:02d}{item.dd:02d}"
                    )
                    continue
                if item.mm == month and item.dd == day:
                    today_parts.append(f"{item.who}！\n")
                elif item.mm > month or (item.mm == month and item.dd > day):
                    nearest1.append(item)
                else:
                    nearest2.append(item)
            nearest1.sort(key=lambda item: (item.mm, item.dd))
            nearest2.sort(key=lambda item: (item.mm, item.dd))
            upcoming_parts: list[str] = []
            for item in nearest1 + nearest2:
                days = date_between((month, day), (item.mm, item.dd), year)
                if days in intervals:
                    upcoming_parts.append(
                        f"{item.who}: {item.mm:02d}{item.dd:02d} 还有 {days} 天！\n"
                    )
            meta = MsgMeta("group", 0, group_id, 0)
            if today_parts:
                await self._safe_send("今天的特殊日子！\n" + "".join(today_parts), meta)
            if upcoming_parts:
                await self._safe_send("接下来的日子：\n" + "".join(upcoming_parts), meta)

    # --------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = trim(message.text)
        if not text.startswith("date.") or meta.message_type != "group":
            return
        command, args = _split_command_line(text)
        can_manage = self.ctx.bot.is_op(meta.user_id) or await self.ctx.bot.is_group_admin(
            meta.group_id, meta.user_id
        )
        group_id = int(meta.group_id)
        if command == "date.help":
            await self.ctx.bot.send(_ADMIN_HELP if can_manage else _PUBLIC_HELP, meta)
        elif command == "date.add":
            await self._command_add(args, meta)
        elif command == "date.del":
            await self._command_del(args, group_id, can_manage, meta)
        elif command == "date.list":
            await self._command_list(group_id, meta)
        elif command == "date.send":
            await self._send_upcoming_msg(self._now(), group_id)
        elif command == "date.inf.add":
            await self._command_inf_add(args, can_manage, meta)
        elif command == "date.inf.del":
            await self._command_inf_del(args, can_manage, meta)
        elif command == "date.inf.list":
            joined = ", ".join(str(value) for value in sorted(self._inform_interval))
            await self.ctx.bot.send(f"提示时长为 {joined} 天", meta)
        else:
            await self.ctx.bot.send(_UNKNOWN_COMMAND, meta)

    async def _command_add(self, args: str, meta: MsgMeta) -> None:
        output: list[str] = []
        group_id = int(meta.group_id)
        for raw_line in args.split("\n"):
            pieces = raw_line.split(None, 1)
            if not pieces:
                continue
            date = pieces[0]
            who = trim(pieces[1]) if len(pieces) > 1 else ""
            if len(date) == 4 and who:
                month = _stoi(date[0:2])
                day = _stoi(date[2:4])
                if month is None or day is None:
                    output.append(f"{date} 日期不是数字\n")
                    continue
                if check_valid_date(month, day):
                    birthdays = self._birthdays.setdefault(group_id, [])
                    birthdays.append(_Birthday(who, month, day))
                    birthdays.sort(key=lambda item: (item.mm, item.dd))
                    output.append(f"加入 {who} 的日期 {date}\n")
                    self._save_config()
                else:
                    output.append(f"{date} 不是一个有效日期！\n")
            elif who:
                output.append(f"{date} 请使用 MMDD 日期格式\n")
            else:
                output.append(f"{date} 请输入事件描述\n")
        await self.ctx.bot.send(trim("".join(output)), meta)

    async def _command_del(self, who: str, group_id: int, can_manage: bool, meta: MsgMeta) -> None:
        if not can_manage:
            await self.ctx.bot.send(_ADMIN_ONLY_TEXT, meta)
            return
        birthdays = self._birthdays.setdefault(group_id, [])
        remaining = [item for item in birthdays if item.who != who]
        if len(remaining) != len(birthdays):
            self._birthdays[group_id] = remaining
            await self.ctx.bot.send(f"删除了 {who} 的日期", meta)
            self._save_config()
        else:
            await self.ctx.bot.send(f"找不到 {who} 的日期", meta)

    async def _command_list(self, group_id: int, meta: MsgMeta) -> None:
        birthdays = self._birthdays.setdefault(group_id, [])
        if birthdays:
            text = "".join(f"{item.who}: {item.mm:02d}{item.dd:02d}\n" for item in birthdays)
        else:
            text = "空空的"
        await self.ctx.bot.send(text, meta)

    async def _command_inf_add(self, args: str, can_manage: bool, meta: MsgMeta) -> None:
        if not can_manage:
            await self.ctx.bot.send(_ADMIN_ONLY_TEXT, meta)
            return
        days = my_string_to_int64(args)
        self._inform_interval.add(days)
        await self.ctx.bot.send(f"提示时长加入 {days} 天", meta)
        self._save_config()

    async def _command_inf_del(self, args: str, can_manage: bool, meta: MsgMeta) -> None:
        if not can_manage:
            await self.ctx.bot.send(_ADMIN_ONLY_TEXT, meta)
            return
        days = my_string_to_int64(args)
        self._inform_interval.discard(days)
        await self.ctx.bot.send(f"提示时长删除 {days} 天", meta)
        self._save_config()

    # ------------------------------------------------------------------- help
    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        if (
            meta is not None
            and meta.message_type == "group"
            and level == HelpLevel.GROUP_ADMIN
            and await self.ctx.bot.is_group_admin(meta.group_id, meta.user_id)
        ):
            return _ADMIN_DESCRIPTION
        return _PUBLIC_DESCRIPTION


PLUGIN = Birthday

__all__ = [
    "PLUGIN",
    "Birthday",
    "check_valid_date",
    "date_between",
]
