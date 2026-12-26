"""Default ``memberchange`` event plugin: welcome new group members.

Port of the C++ ``events/memberchange`` plugin.  ``group_increase`` notices are
turned into internal ``MEMBER_CHANGE_WELCOME`` (1000) messages consumed by
``memberchangef``; both increase and decrease notices are logged.  Like the
original, the member's display name is queried on the way (best effort).
"""

from __future__ import annotations

import math
from typing import Any

from shinxbot import Plugin
from shinxbot.internal import InternalType, make_internal_message

__all__ = ["PLUGIN", "MemberChange"]


def _as_id(value: Any) -> int:
    """Best-effort ``asUInt64`` replacement that never raises on bad input."""

    try:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return max(value, 0)
        if isinstance(value, float):
            return max(int(value), 0) if math.isfinite(value) else 0
        if isinstance(value, str):
            return max(int(value.strip()), 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return 0


class MemberChange(Plugin):
    name = "memberchange"
    version = "1.0.0"
    description = "群成员增减通知：入群欢迎（内部消息 1000）与日志"
    kind = "event"

    async def on_event(self, event: dict[str, Any]) -> None:
        if event.get("post_type") != "notice":
            return
        notice_type = event.get("notice_type")
        if notice_type not in ("group_decrease", "group_increase"):
            return

        group_id = _as_id(event.get("group_id"))
        user_id = _as_id(event.get("user_id"))
        operator_id = _as_id(event.get("operator_id"))

        # The original unconditionally called get_username(user_id, group_id)
        # (and threw away the result, keeping the commented-out welcome text).
        # Keep the lookup for API parity, but skip unusable IDs instead of
        # calling OneBot with user_id=0/group_id=0 and never let a lookup
        # failure block the welcome injection or the log line.
        if user_id > 0 and group_id > 0:
            try:
                await self.ctx.bot.get_username(user_id, group_id)
            except Exception as exc:  # noqa: BLE001 - lookup is best effort
                self.ctx.logger.warning(
                    f"failed to query username for {user_id} in group {group_id}: {exc}"
                )

        if notice_type == "group_decrease":
            self.ctx.logger.info(
                f"member decrease in group {group_id} by {user_id} op {operator_id}"
            )
            return

        await self.ctx.bot.inject_message(
            make_internal_message(InternalType.MEMBER_CHANGE_WELCOME, "", group_id, user_id)
        )
        self.ctx.logger.info(f"member increase in group {group_id} by {user_id}")


PLUGIN = MemberChange
