"""Default ``fudu`` (复读) function plugin.

The fifth consecutive identical group message (ignoring the bot's own
messages) is marked as read and echoed.  The counter keeps counting after the
trigger, exactly like the reference: ``times == 5`` fires once, the sixth
identical message does nothing, and any different message resets it to one.
"""

from __future__ import annotations

from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin

__all__ = ["PLUGIN", "Fudu"]

_REPEAT_THRESHOLD = 5


class Fudu(Plugin):
    name = "fudu"
    version = "1.0.0"
    description = "群聊五次连续复读"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._last: dict[int, str] = {}
        self._times: dict[int, int] = {}

    @staticmethod
    def check(message: str, meta: MsgMeta, bot_qq: int) -> bool:
        return meta.message_type == "group" and meta.user_id != bot_qq

    async def _mark_read(self, meta: MsgMeta) -> None:
        try:
            await self.ctx.bot.call("mark_msg_as_read", {"message_id": meta.message_id})
        except Exception as exc:  # best-effort side effect, never blocks the echo
            self.ctx.logger.warning(f"failed to mark message as read: {exc}")

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        if meta.message_type != "group" or meta.user_id == self.ctx.bot.qq:
            return
        group_id = meta.group_id
        text = message.text
        last = self._last.get(group_id)
        if last is None:
            self._last[group_id] = text
            self._times[group_id] = 1
            return
        if text == last:
            times = self._times.get(group_id, 1) + 1
            self._times[group_id] = times
            if times == _REPEAT_THRESHOLD:
                await self._mark_read(meta)
                await self.ctx.bot.send(text, meta)
            return
        self._last[group_id] = text
        self._times[group_id] = 1

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return ""

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        return False

    async def teardown(self) -> None:
        self._last.clear()
        self._times.clear()


PLUGIN = Fudu
