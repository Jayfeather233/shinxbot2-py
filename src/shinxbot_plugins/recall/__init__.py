"""Recall (delete) a replied-to message (port of ``recall``).

Trigger and behaviour kept from C++
-----------------------------------
A message that contains a ``[CQ:reply,id=...]`` segment *and* the substring
``recall`` (case-sensitive, anywhere in the message) extracts the replied-to
message id and calls ``delete_msg`` with ``{"message_id": <id>}``. Nothing is
replied on success; the help text is unchanged.

All users may invoke this operation for any target id. Like the original
plugin there is no sender/operator/group-admin ownership gate here; the bot QQ
account's own OneBot/QQ permissions ultimately decide whether a deletion
succeeds. Only a syntactically missing target id is refused safely instead of
reading past the end of the message as the C++ parser did.
"""

from __future__ import annotations

from shinxbot import HelpLevel, Message, MsgMeta, Plugin, PluginContext

_REPLY_MARKER = "[CQ:reply,id="
_TRIGGER_WORD = "recall"

_UNVERIFIABLE_TEXT = "无法确认目标消息，撤回已拒绝"


def extract_reply_id(text: str) -> int | None:
    """Extract the replied-to message id like the C++ parser.

    Starts right after the first ``[CQ:reply,id=``, skips non-digits (any
    ``-`` flips the sign), then consumes the first run of digits. Returns
    ``None`` when there is no digit at all.
    """

    position = text.find(_REPLY_MARKER)
    if position < 0:
        return None
    position += len(_REPLY_MARKER)
    length = len(text)
    sign = 1
    while position < length and not ("0" <= text[position] <= "9"):
        if text[position] == "-":
            sign = -1
        position += 1
    if position >= length:
        return None
    value = 0
    while position < length and "0" <= text[position] <= "9":
        value = value * 10 + (ord(text[position]) - 48)
        position += 1
    return sign * value


class Recall(Plugin):
    name = "recall"
    version = "2.1.0"
    description = "回复消息并输入 recall 撤回该消息（所有用户可用）"
    kind = "function"

    def __init__(self, ctx: PluginContext) -> None:
        super().__init__(ctx)

    # --------------------------------------------------------------- messages
    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        text = message.text
        if _REPLY_MARKER not in text or _TRIGGER_WORD not in text:
            return
        target_id = extract_reply_id(text)
        if target_id is None:
            await self.ctx.bot.send(_UNVERIFIABLE_TEXT, meta)
            return
        await self.ctx.bot.call("delete_msg", {"message_id": target_id})
        self.ctx.logger.info(f"recall msg by {meta.user_id}")

    # ------------------------------------------------------------------- help
    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        return "撤回消息：回复某句话输入recall"


PLUGIN = Recall

__all__ = ["PLUGIN", "Recall", "extract_reply_id"]
