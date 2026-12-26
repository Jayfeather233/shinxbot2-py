"""Recall (delete) a replied-to message (port of ``recall``).

Trigger and behaviour kept from C++
-----------------------------------
A message that contains a ``[CQ:reply,id=...]`` segment *and* the substring
``recall`` (case-sensitive, anywhere in the message) extracts the replied-to
message id and calls ``delete_msg`` with ``{"message_id": <id>}``. Nothing is
replied on success; the help text is unchanged.

Security decision (user-approved deviation)
-------------------------------------------
The original let *anyone* delete *any* message id they could embed in a reply
code. Before deleting, this port asks OneBot for the target message
(``get_msg``) and only allows the recall when:

* the target message's sender is the requester (own message), or
* the requester is a bot operator (``ctx.bot.is_op``), or
* the request is made in a group, the target message belongs to that same
  group, and the requester is an owner/admin of that group.

If the target cannot be fetched, its sender cannot be determined, or the
request is malformed, the recall is refused with a short notice and
``delete_msg`` is never called. When privileged checks cannot be completed the
answer is "refuse", never "allow". The helper :func:`extract_reply_id` exposes
the original id parsing (first numeric run after ``[CQ:reply,id=``; a leading
``-`` makes it negative) without reading past the end of the text.
"""

from __future__ import annotations

import asyncio
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin, PluginContext

_REPLY_MARKER = "[CQ:reply,id="
_TRIGGER_WORD = "recall"

_UNVERIFIABLE_TEXT = "无法确认目标消息，撤回已拒绝"
_NOT_OWNER_TEXT = "你只能撤回自己的消息（群管理员或 OP 可撤回他人消息）"


def extract_reply_id(text: str) -> int | None:
    """Extract the replied-to message id exactly like the C++ parser.

    Starts right after the first ``[CQ:reply,id=``, skips non-digits (any
    ``-`` flips the sign), then consumes the first run of digits. Returns
    ``None`` when there is no digit at all (the C++ code read out of bounds).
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


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit() or (
            len(stripped) > 1 and stripped[0] in "+-" and stripped[1:].isdigit()
        ):
            return int(stripped)
    return None


class Recall(Plugin):
    name = "recall"
    version = "2.0.0"
    description = "回复消息并输入 recall 撤回该消息（仅本人消息、群管理员或 OP）"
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
        refusal = await self._authorize_recall(target_id, meta)
        if refusal is not None:
            await self.ctx.bot.send(refusal, meta)
            return
        await self.ctx.bot.call("delete_msg", {"message_id": target_id})
        self.ctx.logger.info(f"recall msg by {meta.user_id}")

    async def _authorize_recall(self, target_id: int, meta: MsgMeta) -> str | None:
        """Return ``None`` when the recall is allowed, else the refusal text."""

        requester = int(meta.user_id)
        if requester <= 0:
            return _UNVERIFIABLE_TEXT
        try:
            response = await self.ctx.bot.call("get_msg", {"message_id": int(target_id)})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.warning(f"get_msg({target_id}) failed: {exc!r}")
            return _UNVERIFIABLE_TEXT
        if not isinstance(response, dict):
            return _UNVERIFIABLE_TEXT
        if response.get("status") == "failed" or response.get("retcode") not in (None, 0, "0"):
            return _UNVERIFIABLE_TEXT
        data = response.get("data")
        if not isinstance(data, dict):
            return _UNVERIFIABLE_TEXT
        sender = data.get("sender")
        raw_sender = sender.get("user_id") if isinstance(sender, dict) else data.get("user_id")
        sender_id = _to_int(raw_sender)
        if sender_id is None or sender_id <= 0:
            # Ownership cannot be verified -> refuse.
            return _UNVERIFIABLE_TEXT

        # 1) Own message.
        if sender_id == requester:
            return None
        # 2) Bot operator.
        if self.ctx.bot.is_op(requester):
            return None
        # 3) Group admin of the group the target message belongs to.
        if meta.message_type == "group" and int(meta.group_id) > 0:
            try:
                target_group = _to_int(data.get("group_id"))
                target_type = data.get("message_type")
                in_same_group = target_group == int(meta.group_id) and target_type in (
                    None,
                    "",
                    "group",
                )
                if in_same_group and await self.ctx.bot.is_group_admin(meta.group_id, requester):
                    return None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ctx.logger.warning(f"无法确认群管理员权限: {exc!r}")
                return _UNVERIFIABLE_TEXT
        return _NOT_OWNER_TEXT

    # ------------------------------------------------------------------- help
    async def help(self, meta: MsgMeta | None, level: HelpLevel = HelpLevel.PUBLIC_ONLY) -> str:
        return "撤回消息：回复某句话输入recall"


PLUGIN = Recall

__all__ = ["PLUGIN", "Recall", "extract_reply_id"]
