"""Default ``original`` function plugin: two-step raw message inspection.

Flow (matching the C++ plugin): a message whose raw text starts with
``.original`` arms a pending state for that user in the current chat, marks
the message as read and replies ``Please send your message.``; the next
message from that user in the same chat is marked as read and echoed with
``cq_encode`` so CQ codes / HTML entities are visible literally.

``.original.help`` is an exact command after ASCII trimming.  Pending state is
scoped per chat (instead of a single process-wide per-user flag) and expires
after :data:`PENDING_TTL_SECONDS` so a forgotten prompt can never swallow a
later unrelated message or leak one chat's message into another.
"""

from __future__ import annotations

import time
from typing import Any

from shinxbot import HelpLevel, Message, MsgMeta, Plugin
from shinxbot.cq import cq_encode, trim

__all__ = ["PLUGIN", "Original", "HELP_TEXT", "PLEASE_SEND_TEXT", "HELP_SHORT"]

HELP_TEXT = "消息解析帮助\n.original后发送要解析的消息，或用.original回复需要解析的消息"
PLEASE_SEND_TEXT = "Please send your message."
HELP_SHORT = "消息解析：返回qq消息的原始内容。帮助：.original.help"

PENDING_TTL_SECONDS = 600.0
MAX_PENDING = 4096

_PendingKey = tuple[str, int, int]


class Original(Plugin):
    name = "original"
    version = "1.0.0"
    description = "消息解析：返回qq消息的原始内容"
    kind = "function"

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        # (message_type, group_id, user_id) -> monotonic expiry timestamp
        self._pending: dict[_PendingKey, float] = {}
        self.pending_ttl = PENDING_TTL_SECONDS
        self.max_pending = MAX_PENDING

    @staticmethod
    def _key(meta: MsgMeta) -> _PendingKey:
        return (str(meta.message_type), int(meta.group_id), int(meta.user_id))

    def _prune(self, now: float) -> None:
        expired = [key for key, expiry in self._pending.items() if expiry <= now]
        for key in expired:
            self._pending.pop(key, None)

    def _is_pending(self, key: _PendingKey, now: float) -> bool:
        expiry = self._pending.get(key)
        if expiry is None:
            return False
        if expiry <= now:
            self._pending.pop(key, None)
            return False
        return True

    def _arm(self, key: _PendingKey, now: float) -> None:
        self._prune(now)
        while len(self._pending) >= max(1, int(self.max_pending)):
            oldest = next(iter(self._pending))
            self._pending.pop(oldest, None)
        self._pending[key] = now + float(self.pending_ttl)

    @staticmethod
    def check(message: str, pending: bool = False) -> bool:
        return message.startswith(".original") or pending

    async def _mark_read(self, meta: MsgMeta) -> None:
        try:
            await self.ctx.bot.call("mark_msg_as_read", {"message_id": meta.message_id})
        except Exception as exc:  # best-effort read receipt
            self.ctx.logger.warning(f"failed to mark message as read: {exc}")

    async def on_message(self, message: Message, meta: MsgMeta) -> None:
        raw = message.text
        key = self._key(meta)
        now = time.monotonic()
        pending = self._is_pending(key, now)
        if not self.check(raw, pending):
            return

        if trim(raw) == ".original.help":
            await self.ctx.bot.send(HELP_TEXT, meta)
            return

        await self._mark_read(meta)
        if not pending:
            self._arm(key, now)
            await self.ctx.bot.send(PLEASE_SEND_TEXT, meta)
            return

        self._pending.pop(key, None)
        response = cq_encode(raw)
        await self.ctx.bot.send(response, meta)
        self.ctx.logger.info(f"original at group {meta.group_id} by {meta.user_id}")

    async def help(
        self, meta: MsgMeta | None = None, level: HelpLevel = HelpLevel.PUBLIC_ONLY
    ) -> str:
        return HELP_SHORT

    async def reload_state(self, meta: MsgMeta | None) -> bool:
        return False

    async def teardown(self) -> None:
        self._pending.clear()


PLUGIN = Original
