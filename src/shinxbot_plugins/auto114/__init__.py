"""Default ``auto114`` function plugin: 恶臭数字论证器."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import trim

__all__ = [
    "PLUGIN",
    "Auto114",
    "PACKAGE_HOMODATA_PATH",
    "getans",
    "find_min",
    "load_homodata",
    "parse_homodata",
    "parse_int64_prefix",
]

PACKAGE_HOMODATA_PATH = Path(__file__).resolve().with_name("homodata.txt")

_NEGATIVE_PREFIX = "(11-4-5+1-4)*"
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1
_REPLY_114514 = "这么臭的数字有必要论证吗（恼）"
_HELP_TEXT = "恶臭数字论证器：*homo <数字>"


def parse_homodata(text: str) -> list[tuple[int, str]]:
    """Parse ``num ans`` pairs in file order, like the C++ stream extraction."""

    tokens = text.split()
    table: list[tuple[int, str]] = []
    index = 0
    while index + 1 < len(tokens):
        num_token = tokens[index]
        ans = tokens[index + 1]
        index += 2
        try:
            num = int(num_token)
        except ValueError:
            # The reference expects a well-formed table; stop instead of looping.
            break
        if ans:
            table.append((num, ans))
    return table


def load_homodata(path: str | Path) -> list[tuple[int, str]]:
    try:
        return parse_homodata(Path(path).read_text(encoding="utf-8"))
    except OSError:
        return []


def find_min(input_value: int, table: Sequence[tuple[int, str]]) -> int:
    for index, (num, _ans) in enumerate(table):
        if num <= input_value:
            return index
    return -1


def getans(input_value: int, table: Sequence[tuple[int, str]]) -> str:
    """Port of ``auto114::getans`` including recursive formatting."""

    if input_value == _INT64_MIN:
        return "No bigInt"
    if input_value < 0:
        return _NEGATIVE_PREFIX + "(" + getans(-input_value, table) + ")"
    pos = find_min(input_value, table)
    if pos == -1:
        return "Unexpected error"
    num, ans = table[pos]
    if input_value == num:
        return ans
    if num == 0:
        # The reference divides by zero here for an incomplete/custom table.
        return "Unexpected error"
    quotient, remainder = divmod(input_value, num)
    if quotient == 1:
        return ans + "+" + getans(remainder, table)
    return "(" + getans(quotient, table) + ")*(" + ans + ")+" + getans(remainder, table)


def parse_int64_prefix(text: str) -> int:
    """Emulate ``std::istringstream(text) >> int64_t`` (C++11 value rules)."""

    i = 0
    n = len(text)
    while i < n and text[i] in " \t\n\v\f\r":
        i += 1
    sign = 1
    if i < n and text[i] in "+-":
        if text[i] == "-":
            sign = -1
        i += 1
    digits_start = i
    limit = _INT64_MAX if sign > 0 else (1 << 63)
    value = 0
    overflow = False
    while i < n and "0" <= text[i] <= "9":
        digit = ord(text[i]) - ord("0")
        if not overflow:
            if value > (limit - digit) // 10:
                overflow = True
                value = limit
            else:
                value = value * 10 + digit
        i += 1
    if i == digits_start:
        return 0
    if overflow:
        return _INT64_MAX if sign > 0 else _INT64_MIN
    return value if sign > 0 else -value


class Auto114(Plugin):
    name = "auto114"
    version = "1.0.0"
    description = "恶臭数字论证器"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._table: list[tuple[int, str]] | None = None

    def _paths(self) -> tuple[Path, Path]:
        # Packaged data is always available; a deployed resource file is kept as
        # a fallback if the package data is removed from an installation.
        return PACKAGE_HOMODATA_PATH, self.ctx.resource_root / "auto114" / "homodata.txt"

    def _load_table(self) -> list[tuple[int, str]]:
        package_path, resource_path = self._paths()
        for path in (package_path, resource_path):
            try:
                return parse_homodata(path.read_text(encoding="utf-8"))
            except OSError:
                continue
        self.ctx.logger.error(f"Missing file: {resource_path}")
        return []

    def _ensure_table(self) -> list[tuple[int, str]]:
        if self._table is None:
            self._table = self._load_table()
        return self._table

    async def setup(self) -> None:
        self._table = self._load_table()

    def check(self, message: str) -> bool:
        return message.startswith("*homo ") or message.startswith("homo ")

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text
        if not self.check(text):
            return

        if text.startswith("*homo "):
            body = trim(text[len("*homo ") :])
            text = "homo " + body

        await self.ctx.bot.call("mark_msg_as_read", {"message_id": meta.message_id})
        input_value = parse_int64_prefix(text[4:])
        self.ctx.logger.info(f"auto114 at group {meta.group_id} by user {meta.user_id}")
        if input_value == 114514:
            await self.ctx.bot.send(_REPLY_114514, meta)
        else:
            answer = getans(input_value, self._ensure_table())
            await self.ctx.bot.send(f"{input_value}={answer}", meta)

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return _HELP_TEXT


PLUGIN = Auto114
