"""Default ``dice`` function plugin: roll dice expressions and show the trace."""

from __future__ import annotations

import random
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import trim

from .tokenizer import (
    DiceError,
    DiceMode,
    ExpTree,
    Lexer,
    OpType,
    Parser,
    Token,
    TokenType,
    format_reply,
    reduce_all,
)

__all__ = [
    "PLUGIN",
    "Dice",
    "DiceError",
    "DiceMode",
    "ExpTree",
    "Lexer",
    "OpType",
    "Parser",
    "Token",
    "TokenType",
    "check_trigger",
    "format_reply",
    "reduce_all",
]


def check_trigger(message: str) -> bool:
    """Port of ``dice::check`` (performed on the untrimmed message)."""

    return "d" in message or "D" in message or (len(message) > 1 and message[0] == ".")


class Dice(Plugin):
    name = "dice"
    version = "1.0.0"
    description = "骰子投掷表达式计算"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        # Tests may replace this with ``random.Random(seed)`` or a scripted RNG.
        self.rng: Any = random.SystemRandom()

    def check(self, message: str) -> bool:
        return check_trigger(message)

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text
        if not check_trigger(text):
            return

        expression = trim(text)
        if expression.startswith("."):
            expression = expression[1:]
        try:
            body = format_reply(expression, self.rng)
            reply = f"[CQ:reply,id={meta.message_id}]{body}"
            await self.ctx.bot.send(reply, meta)
            self.ctx.logger.info(f"dice_module: user {meta.user_id} rolled {expression}")
        except Exception:
            # The C++ plugin wraps parsing/evaluation in a catch-all and ignores
            # malformed expressions without sending an error message.
            return

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return (
            "骰子投掷：输入如 d20、3d6、3d6+5、2d6+2d4+3、"
            "min(3d6)、max(2d6)、.2d6+2d4+3 的表达式进行投掷"
        )


PLUGIN = Dice
